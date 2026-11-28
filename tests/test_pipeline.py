"""Pipeline, quality gate and API tests. Run: pytest -q (from the project root)."""
from app import config as C
from app import generator as G
from app.pipeline import _num, _parse_date


# ---------------------------------------------------------------- cleaning helpers
def test_parse_mixed_date_formats():
    assert _parse_date("2026-09-03") == "2026-09-03"
    assert _parse_date("03/09/2026") == "2026-09-03"
    assert _parse_date("03 Sep 2026") == "2026-09-03"
    assert _parse_date("Sept third") is None


def test_parse_money_and_numbers():
    assert _num("P 1,234.50") == 1234.5
    assert _num("R 2,000.00") == 2000.0
    assert _num("12,572") == 12572.0
    assert _num("") is None and _num("abc") is None


def test_generator_is_deterministic(tmp_path):
    a = [p.read_bytes() for p in G.write_batch(tmp_path / "a", 5) if p.suffix == ".csv"]
    b = [p.read_bytes() for p in G.write_batch(tmp_path / "b", 5) if p.suffix == ".csv"]
    assert a == b


# ---------------------------------------------------------------- backfill
def test_backfill_publishes_and_all_checks_pass(client):
    runs = client.get("/api/runs").json()
    first = runs[-1]
    assert first["status"] == "published" and first["files_in"] == 3 * C.HISTORY_DAYS + 2
    detail = client.get(f"/api/runs/{first['id']}").json()
    assert [c["name"] for c in detail["checks"] if c["status"] == "fail"] == []


def test_gold_matches_an_independent_recalculation(client):
    """Recompute one shipment's revenue and costs by hand from its lineage."""
    ship = client.get("/api/shipments?sort=booking_date&limit=1").json()[0]
    L = client.get(f"/api/lineage/{ship['shipment_ref']}").json()
    g = L["gold"]
    line_haul = max(g["min_charge"], g["rate_per_km"] * g["distance_km"])
    assert abs(g["revenue"] - line_haul * (1 + g["fuel_surcharge_pct"] / 100)) < 1e-6
    fuel_day = sum(f["amount_bwp"] for f in L["fuel"])
    assert abs(g["fuel_cost"] - fuel_day * L["fuel_share"]["share"]) < 1e-6
    assert abs(g["driver_cost"] - g["distance_km"] * C.DRIVER_COST_PER_KM) < 1e-6
    assert g["toll_cost"] == C.ROUTES[g["route_code"]][3]
    assert abs(g["vehicle_fixed_cost"] - g["distance_km"] * C.VEHICLES[g["vehicle_id"]][2]) < 1e-6
    total = g["fuel_cost"] + g["driver_cost"] + g["toll_cost"] + g["handling_cost"] + g["vehicle_fixed_cost"]
    assert abs(g["margin"] - (g["revenue"] - total)) < 1e-6


def test_fuel_reconciles_and_totals_add_up(client):
    t = client.get("/api/overview").json()["totals"]
    parts = sum(t[k] for k in ("fuel_cost", "driver_cost", "toll_cost", "handling_cost", "vehicle_fixed_cost"))
    assert abs(parts - t["total_cost"]) < 1e-6
    assert abs(t["revenue"] - t["total_cost"] - t["margin"]) < 1e-6
    by_route = client.get("/api/profit/route").json()
    assert abs(sum(r["revenue"] for r in by_route) - t["revenue"]) < 1e-3


def test_rate_revision_is_effective_dated(client):
    """KFF on GBE-JNB uses the original rate before the revision date and the new one after."""
    change = G.batch_date(C.RATE_CHANGE_DAY).isoformat()
    rows = client.get("/api/shipments?customer=KFF&route=GBE-JNB&sort=booking_date&limit=500").json()
    before = {r["rate_per_km"] for r in rows if r["booking_date"] < change}
    after = {r["rate_per_km"] for r in rows if r["booking_date"] >= change}
    assert before == {C.LANES[("KFF", "GBE-JNB")][0]}
    assert after == {C.RATE_REVISIONS[("KFF", "GBE-JNB")][0]}


def test_duplicates_merged_and_latest_export_wins(client):
    ships = client.get("/api/shipments?limit=500").json()
    refs = [s["shipment_ref"] for s in ships]
    assert len(refs) == len(set(refs))
    # Find a booking that was re-exported and check the later export was used.
    for s in ships[:200]:
        L = client.get(f"/api/lineage/{s['shipment_ref']}").json()
        if len(L["booking_versions"]) > 1:
            used = [v for v in L["booking_versions"] if v["used"]]
            assert used and used[0]["bronze_id"] == max(v["bronze_id"] for v in L["booking_versions"])
            return
    raise AssertionError("expected at least one re-exported booking in the sample")


def test_quarantine_keeps_bad_rows_with_reasons(client):
    q = client.get("/api/quarantine").json()
    rules = {r["rule"] for r in q["summary"]}
    assert {"unknown_customer", "non_positive_distance", "litres_exceed_tank"} <= rules
    assert all(r["payload"] and r["file_name"] for r in q["rows"])


def test_profit_dimensions_and_bad_dimension(client):
    for d in ("route", "customer", "vehicle", "month", "lane"):
        assert client.get(f"/api/profit/{d}").status_code == 200
    assert client.get("/api/profit/colour").status_code == 404


def test_loss_making_lane_is_visible(client):
    lanes = client.get("/api/profit/lane").json()
    assert lanes[0]["key"] == "SAC / FRW-LUN" and lanes[0]["margin"] < 0


# ---------------------------------------------------------------- nightly runs
def test_clean_night_publishes(fresh):
    before = fresh.get("/api/overview").json()["totals"]["shipments"]
    run = fresh.post("/api/pipeline/next-night", json={"mode": "clean"}).json()
    assert run["status"] == "published", run["message"]
    after = fresh.get("/api/overview").json()["totals"]["shipments"]
    assert after > before


def test_bad_batch_is_rejected_and_gold_unchanged(fresh):
    before = fresh.get("/api/overview").json()["totals"]
    live_before = fresh.get("/api/meta").json()["published_run"]["id"]
    run = fresh.post("/api/pipeline/next-night", json={"mode": "bad"}).json()
    assert run["status"] == "rejected"
    failed = {c["name"] for c in run["checks"] if c["status"] == "fail"}
    assert "schema: warehouse" in failed
    assert fresh.get("/api/overview").json()["totals"] == before
    assert fresh.get("/api/meta").json()["published_run"]["id"] == live_before
    # The next clean night still publishes, without the rejected night's data.
    nxt = fresh.post("/api/pipeline/next-night", json={"mode": "clean"}).json()
    assert nxt["status"] == "published"
    bad_day = run["batch_dates"]
    assert fresh.get(f"/api/shipments?start={bad_day}&end={bad_day}").json() == []


def test_rerun_with_no_new_files_changes_nothing(fresh):
    from app import main
    from app import pipeline as P
    r = P.run_pipeline(main.engine, main.DATA_DIR, "manual")
    assert r["status"] == "nothing_new"


def test_invalid_mode_rejected(client):
    assert client.post("/api/pipeline/next-night", json={"mode": "chaos"}).status_code == 422


def test_unknown_shipment_lineage_404(client):
    assert client.get("/api/lineage/NOPE-1").status_code == 404
