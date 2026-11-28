"""The nightly pipeline: landing files -> bronze -> silver -> gold, with quality gates.

Bronze  every row exactly as it arrived (JSON text), with its file and row number. Append-only.
Silver  typed, cleaned and de-duplicated records. Rows that break a rule go to quarantine
        with the rule and the reason, instead of being dropped silently.
Gold    profit per shipment (revenue and five cost lines) plus unallocated fuel.

Silver and gold are rebuilt from bronze on every run into *_next tables. Quality checks run
against the *_next tables; only if no error-level check fails are they swapped in. A failed
run leaves the dashboard on the last good version and marks that night's files rejected.
"""
import csv
import hashlib
import json
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
from openpyxl import load_workbook
from sqlalchemy import delete, insert, inspect, select, text, update

from . import config as C
from .db import (bronze, checks, dim_customer, dim_route, dim_vehicle, files, kv, meta,
                 quarantine, runs)

LOCK = threading.RLock()   # re-entrant: reset holds it while it re-runs the backfill
SILVER = ["silver_shipments", "silver_fuel", "silver_handling", "silver_rates"]
GOLD = ["gold_vehicle_day", "gold_fuel_day", "gold_shipment_profit", "gold_unallocated_fuel"]
DATE_FORMATS = ("%Y-%m-%d", "%d/%m/%Y", "%d %b %Y")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------- setup
def init_db(engine) -> None:
    meta.create_all(engine)
    with engine.begin() as cx:
        for t in (dim_route, dim_customer, dim_vehicle):
            cx.execute(delete(t))
        cx.execute(insert(dim_route), [
            {"route_code": k, "origin": o, "destination": d, "default_km": km, "toll_bwp": toll,
             "cross_border": int(ccy != "BWP")}
            for k, (o, d, km, toll, ccy) in C.ROUTES.items()])
        cx.execute(insert(dim_customer), [
            {"customer_code": k, "customer_name": v} for k, v in C.CUSTOMERS.items()])
        cx.execute(insert(dim_vehicle), [
            {"vehicle_id": k, "vehicle_type": t, "litres_per_km": lpk, "fixed_cost_per_km": fx,
             "tank_litres": tank} for k, (t, lpk, fx, tank, _c) in C.VEHICLES.items()])


def drop_all(engine) -> None:
    names = inspect(engine).get_table_names()
    with engine.begin() as cx:
        for n in SILVER + GOLD:
            for suffix in ("", "_next"):
                if n + suffix in names:
                    cx.execute(text(f"DROP TABLE {n}{suffix}"))
    meta.drop_all(engine)


def state(engine, key: str):
    with engine.connect() as cx:
        return cx.execute(select(kv.c.value).where(kv.c.key == key)).scalar()


def _set_state(cx, key: str, value) -> None:
    cx.execute(delete(kv).where(kv.c.key == key))
    cx.execute(insert(kv).values(key=key, value=str(value)))


# ---------------------------------------------------------------------------- ingest (bronze)
def _source_of(name: str) -> str | None:
    for s in ("bookings", "fuel", "warehouse", "rates"):
        if name.startswith(s + "_"):
            return s
    return None


def _read_rows(path: Path) -> tuple[list[str], list[dict]]:
    if path.suffix == ".csv":
        with open(path, newline="", encoding="utf-8") as f:
            r = csv.DictReader(f)
            return list(r.fieldnames or []), [dict(row) for row in r]
    # Excel rate card: find the header row, read until the first blank row.
    ws = load_workbook(path, read_only=True, data_only=True).active
    grid = [list(r) for r in ws.iter_rows(values_only=True)]
    header_idx = next((i for i, r in enumerate(grid) if r and "Customer" in r and "Lane" in r), None)
    if header_idx is None:
        return [], []
    header = [str(h) for h in grid[header_idx] if h is not None]
    rows = []
    for r in grid[header_idx + 1:]:
        if not r or all(v is None for v in r):
            break
        rows.append({h: (None if v is None else str(v)) for h, v in zip(header, r)})
    return header, rows


def ingest(engine, data_dir: Path, run_id: int) -> list[int]:
    """Land every file not seen before into bronze. Returns the new file ids."""
    landing = Path(data_dir) / "landing"
    with engine.connect() as cx:
        seen = {(r.file_name, r.checksum) for r in cx.execute(select(files.c.file_name, files.c.checksum))}
    new_ids = []
    for folder in sorted(p for p in landing.glob("*") if p.is_dir()):
        for path in sorted(folder.iterdir()):
            source = _source_of(path.name)
            if source is None:
                continue
            checksum = hashlib.sha256(path.read_bytes()).hexdigest()
            if (path.name, checksum) in seen:
                continue
            header, rows = _read_rows(path)
            key_col = {"bookings": "shipment_ref", "fuel": "txn_id", "warehouse": "shipment_ref"}.get(source)
            with engine.begin() as cx:
                fid = cx.execute(insert(files).values(
                    run_id=run_id, file_name=path.name, source=source, batch_date=folder.name,
                    checksum=checksum, rows=len(rows), columns=json.dumps(header), status="pending",
                    ingested_at=now())).inserted_primary_key[0]
                if rows:
                    cx.execute(insert(bronze), [
                        {"file_id": fid, "source": source, "source_row": i + 1,
                         "record_key": (row.get(key_col) or "").strip() or None if key_col else None,
                         "payload": json.dumps(row)}
                        for i, row in enumerate(rows)])
            new_ids.append(fid)
    return new_ids


# ---------------------------------------------------------------------------- silver
def _parse_date(v) -> str | None:
    v = (v or "").strip()
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(v, fmt).date().isoformat()
        except ValueError:
            pass
    return None


def _num(v) -> float | None:
    if v is None:
        return None
    s = str(v).strip()
    for sym in ("P ", "R ", "K "):
        if s.startswith(sym):
            s = s[len(sym):]
    s = s.replace(",", "").replace(" ", "")
    if s == "":
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _bronze_frame(engine, source: str, file_ids: list[int]) -> list[dict]:
    if not file_ids:
        return []
    with engine.connect() as cx:
        res = cx.execute(select(bronze.c.id, bronze.c.file_id, bronze.c.payload)
                         .where(bronze.c.source == source, bronze.c.file_id.in_(file_ids))
                         .order_by(bronze.c.id))
        return [{"_bronze_id": r.id, "_file_id": r.file_id, **json.loads(r.payload)} for r in res]


def build_silver(engine, file_ids: list[int]) -> tuple[dict[str, pd.DataFrame], list[dict]]:
    """Clean every usable bronze row. Returns silver frames and quarantine entries."""
    q: list[dict] = []

    def reject(row, source, rule, detail, key=None):
        q.append({"bronze_id": row["_bronze_id"], "source": source, "record_key": key, "rule": rule,
                  "detail": detail})

    # Rates first: shipments need them.
    rates = []
    for r in _bronze_frame(engine, "rates", file_ids):
        cust, lane = (r.get("Customer") or "").strip().upper(), (r.get("Lane") or "").strip().upper()
        rate, mn, sur = _num(r.get("Rate / km (BWP)")), _num(r.get("Minimum charge (BWP)")), _num(r.get("Fuel surcharge %"))
        vf = _parse_date(r.get("Valid from"))
        if cust not in C.CUSTOMERS or lane not in C.ROUTES:
            reject(r, "rates", "unknown_lane", f"{cust} / {lane}", f"{cust}:{lane}")
        elif None in (rate, mn, sur) or vf is None:
            reject(r, "rates", "unparseable_value", "rate, minimum, surcharge or date not readable", f"{cust}:{lane}")
        elif not (0 < rate < 100):
            reject(r, "rates", "rate_out_of_range", f"rate per km {rate}", f"{cust}:{lane}")
        else:
            rates.append({"customer_code": cust, "route_code": lane, "rate_per_km": rate, "min_charge": mn,
                          "fuel_surcharge_pct": sur, "valid_from": vf, "bronze_id": r["_bronze_id"]})
    rates_df = pd.DataFrame(rates, columns=["customer_code", "route_code", "rate_per_km", "min_charge",
                                            "fuel_surcharge_pct", "valid_from", "bronze_id"])
    rates_df = rates_df.sort_values("bronze_id").drop_duplicates(["customer_code", "route_code", "valid_from"], keep="last")
    rate_starts: dict[tuple, list[str]] = {}
    for rr in rates_df.itertuples():
        rate_starts.setdefault((rr.customer_code, rr.route_code), []).append(rr.valid_from)

    # Bookings.
    ships = []
    for r in _bronze_frame(engine, "bookings", file_ids):
        ref = (r.get("shipment_ref") or "").strip()
        cust = (r.get("customer_code") or "").strip().upper()
        route = (r.get("route_code") or "").strip().upper()
        vid = (r.get("vehicle_id") or "").strip().upper()
        d = _parse_date(r.get("booking_date"))
        dist_raw = (r.get("distance_km") or "").strip()
        dist = _num(dist_raw)
        status = (r.get("status") or "").strip().title()
        if not ref:
            reject(r, "bookings", "missing_key", "no shipment_ref"); continue
        if d is None:
            reject(r, "bookings", "unparseable_date", f"booking_date '{r.get('booking_date')}'", ref); continue
        if cust not in C.CUSTOMERS:
            reject(r, "bookings", "unknown_customer", f"customer_code '{r.get('customer_code')}'", ref); continue
        if route not in C.ROUTES:
            reject(r, "bookings", "unknown_route", f"route_code '{r.get('route_code')}'", ref); continue
        if vid not in C.VEHICLES:
            reject(r, "bookings", "unknown_vehicle", f"vehicle_id '{r.get('vehicle_id')}'", ref); continue
        if status not in ("Delivered", "Cancelled"):
            reject(r, "bookings", "unknown_status", f"status '{r.get('status')}'", ref); continue
        imputed = 0
        if dist_raw == "":
            dist, imputed = float(C.ROUTES[route][2]), 1
        elif dist is None:
            reject(r, "bookings", "unparseable_value", f"distance_km '{dist_raw}'", ref); continue
        if dist <= 0:
            reject(r, "bookings", "non_positive_distance", f"distance_km {dist_raw}", ref); continue
        if dist > C.DISTANCE_MAX_KM:
            reject(r, "bookings", "distance_out_of_range", f"distance_km {dist}", ref); continue
        if status == "Delivered" and not any(v <= d for v in rate_starts.get((cust, route), [])):
            reject(r, "bookings", "no_rate_for_lane", f"no rate card for {cust} on {route} valid on {d}", ref); continue
        ships.append({"shipment_ref": ref, "booking_date": d, "customer_code": cust, "route_code": route,
                      "vehicle_id": vid, "pallets": int(_num(r.get("pallets")) or 0),
                      "weight_kg": _num(r.get("weight_kg")), "distance_km": dist, "distance_imputed": imputed,
                      "status": status, "exported_at": (r.get("exported_at") or "").strip(),
                      "bronze_id": r["_bronze_id"]})
    ships_df = pd.DataFrame(ships, columns=["shipment_ref", "booking_date", "customer_code", "route_code",
                                            "vehicle_id", "pallets", "weight_kg", "distance_km",
                                            "distance_imputed", "status", "exported_at", "bronze_id"])
    dup_count = int(ships_df.duplicated("shipment_ref").sum())
    ships_df = (ships_df.sort_values(["exported_at", "bronze_id"])
                .drop_duplicates("shipment_ref", keep="last").sort_values("bronze_id"))
    valid_refs = set(ships_df["shipment_ref"])
    quarantined_refs = {e["record_key"] for e in q if e["source"] == "bookings"} - valid_refs

    # Fuel.
    fuel = []
    for r in _bronze_frame(engine, "fuel", file_ids):
        txn = (r.get("txn_id") or "").strip()
        card = (r.get("card_no") or "").strip()
        ccy = (r.get("currency") or "").strip().upper()
        litres, amount = _num(r.get("litres")), _num(r.get("amount"))
        d = _parse_date((r.get("txn_time") or "")[:10])
        if not txn:
            reject(r, "fuel", "missing_key", "no txn_id"); continue
        if card not in C.CARD_TO_VEHICLE:
            reject(r, "fuel", "unknown_card", f"card_no '{card}'", txn); continue
        if ccy not in C.FX_TO_BWP:
            reject(r, "fuel", "unknown_currency", f"currency '{ccy}'", txn); continue
        if d is None or litres is None or amount is None:
            reject(r, "fuel", "unparseable_value", "date, litres or amount not readable", txn); continue
        vid = C.CARD_TO_VEHICLE[card]
        if litres <= 0 or litres > C.VEHICLES[vid][3]:
            reject(r, "fuel", "litres_exceed_tank", f"{litres} L on a {C.VEHICLES[vid][3]} L tank", txn); continue
        fuel.append({"txn_id": txn, "txn_date": d, "vehicle_id": vid, "litres": litres, "amount_local": amount,
                     "currency": ccy, "amount_bwp": amount * C.FX_TO_BWP[ccy], "bronze_id": r["_bronze_id"]})
    fuel_df = pd.DataFrame(fuel, columns=["txn_id", "txn_date", "vehicle_id", "litres", "amount_local",
                                          "currency", "amount_bwp", "bronze_id"])
    fuel_df = fuel_df.drop_duplicates("txn_id", keep="last")

    # Warehouse handling.
    hand = []
    for r in _bronze_frame(engine, "warehouse", file_ids):
        ref = (r.get("shipment_ref") or "").strip()
        mins = _num(r.get("handling_minutes"))
        if not ref:
            reject(r, "warehouse", "missing_key", "no shipment_ref"); continue
        if ref in quarantined_refs:
            reject(r, "warehouse", "booking_quarantined", f"booking {ref} is in quarantine", ref); continue
        if ref not in valid_refs:
            reject(r, "warehouse", "orphan_record", f"no booking {ref} in any file", ref); continue
        if mins is None or mins < 0 or mins > 600:
            reject(r, "warehouse", "unparseable_value", f"handling_minutes '{r.get('handling_minutes')}'", ref); continue
        hand.append({"shipment_ref": ref, "warehouse": (r.get("warehouse") or "").strip().upper(),
                     "pallets_handled": int(_num(r.get("pallets_handled")) or 0), "handling_minutes": mins,
                     "bronze_id": r["_bronze_id"]})
    hand_df = pd.DataFrame(hand, columns=["shipment_ref", "warehouse", "pallets_handled", "handling_minutes",
                                          "bronze_id"]).drop_duplicates("shipment_ref", keep="last")

    frames = {"silver_shipments": ships_df, "silver_fuel": fuel_df, "silver_handling": hand_df,
              "silver_rates": rates_df}
    frames["_stats"] = pd.DataFrame([{"duplicates_removed": dup_count,
                                      "distance_imputed": int(ships_df["distance_imputed"].sum())}])
    return frames, q


# ---------------------------------------------------------------------------- gold
def build_gold(cx) -> None:
    """Gold tables in plain SQL that runs on both SQLite and PostgreSQL."""
    cx.execute(text("""
        CREATE TABLE gold_vehicle_day_next AS
        SELECT vehicle_id, booking_date AS day, SUM(distance_km) AS km, COUNT(*) AS shipments
        FROM silver_shipments_next WHERE status = 'Delivered'
        GROUP BY vehicle_id, booking_date"""))
    cx.execute(text("""
        CREATE TABLE gold_fuel_day_next AS
        SELECT vehicle_id, txn_date AS day, SUM(amount_bwp) AS fuel_bwp, SUM(litres) AS litres
        FROM silver_fuel_next GROUP BY vehicle_id, txn_date"""))
    cx.execute(text(f"""
        CREATE TABLE gold_shipment_profit_next AS
        SELECT b.*,
               b.fuel_cost + b.driver_cost + b.toll_cost + b.handling_cost + b.vehicle_fixed_cost AS total_cost,
               b.revenue - (b.fuel_cost + b.driver_cost + b.toll_cost + b.handling_cost + b.vehicle_fixed_cost) AS margin
        FROM (
          SELECT s.shipment_ref, s.booking_date, SUBSTR(s.booking_date, 1, 7) AS month,
                 s.customer_code, s.route_code, s.vehicle_id, s.distance_km, s.pallets,
                 r.rate_per_km, r.min_charge, r.fuel_surcharge_pct, r.valid_from AS rate_valid_from,
                 (CASE WHEN r.rate_per_km * s.distance_km > r.min_charge
                       THEN r.rate_per_km * s.distance_km ELSE r.min_charge END)
                   * (1 + r.fuel_surcharge_pct / 100.0) AS revenue,
                 COALESCE(f.fuel_bwp, 0) * s.distance_km / vd.km AS fuel_cost,
                 s.distance_km * {float(C.DRIVER_COST_PER_KM)} AS driver_cost,
                 dr.toll_bwp AS toll_cost,
                 COALESCE(h.handling_minutes, 0) * {float(C.HANDLING_COST_PER_MINUTE)} AS handling_cost,
                 s.distance_km * dv.fixed_cost_per_km AS vehicle_fixed_cost
          FROM silver_shipments_next s
          JOIN silver_rates_next r
            ON r.customer_code = s.customer_code AND r.route_code = s.route_code
           AND r.valid_from = (SELECT MAX(r2.valid_from) FROM silver_rates_next r2
                               WHERE r2.customer_code = s.customer_code AND r2.route_code = s.route_code
                                 AND r2.valid_from <= s.booking_date)
          JOIN gold_vehicle_day_next vd ON vd.vehicle_id = s.vehicle_id AND vd.day = s.booking_date
          LEFT JOIN gold_fuel_day_next f ON f.vehicle_id = s.vehicle_id AND f.day = s.booking_date
          LEFT JOIN silver_handling_next h ON h.shipment_ref = s.shipment_ref
          JOIN dim_route dr ON dr.route_code = s.route_code
          JOIN dim_vehicle dv ON dv.vehicle_id = s.vehicle_id
          WHERE s.status = 'Delivered'
        ) b"""))
    cx.execute(text("""
        CREATE TABLE gold_unallocated_fuel_next AS
        SELECT f.vehicle_id, f.day, f.fuel_bwp, f.litres
        FROM gold_fuel_day_next f
        LEFT JOIN gold_vehicle_day_next vd ON vd.vehicle_id = f.vehicle_id AND vd.day = f.day
        WHERE vd.vehicle_id IS NULL"""))


# ---------------------------------------------------------------------------- checks
def run_checks(cx, run_id: int, new_files: list[dict], new_rows: int, new_quarantined: int,
               stats: dict) -> list[dict]:
    out = []

    def add(name, layer, severity, ok, observed, expected, detail="", warn=False):
        status = "pass" if ok else ("warn" if severity == "warn" or warn else "fail")
        out.append({"run_id": run_id, "name": name, "layer": layer, "severity": severity, "status": status,
                    "observed": str(observed), "expected": str(expected), "detail": detail})

    one = lambda sql: cx.execute(text(sql)).scalar()

    # Bronze: schema and row counts of tonight's files, one check per source.
    for source in ("bookings", "fuel", "warehouse", "rates"):
        fs = [f for f in new_files if f["source"] == source]
        if not fs:
            continue
        broken = []
        for f in fs:
            missing = [c for c in C.REQUIRED_COLUMNS[source] if c not in json.loads(f["columns"])]
            if missing:
                broken.append(f"{f['file_name']} missing {', '.join(missing)}")
        add(f"schema: {source}", "bronze", "error", not broken,
            f"{len(fs) - len(broken)} of {len(fs)} files OK", "required columns present", "; ".join(broken))
    bfs = [f for f in new_files if f["source"] == "bookings"]
    empty = [f["file_name"] for f in bfs if f["rows"] == 0]
    if bfs:
        add("row count: bookings", "bronze", "error", not empty,
            f"{sum(f['rows'] for f in bfs)} rows in {len(bfs)} files", "every file > 0 rows", ", ".join(empty))

    # Silver.
    rate = (new_quarantined / new_rows) if new_rows else 0.0
    status_ok = rate <= C.QUARANTINE_WARN
    out_status = "pass" if status_ok else ("warn" if rate <= C.QUARANTINE_FAIL else "fail")
    out.append({"run_id": run_id, "name": "quarantine rate (new rows)", "layer": "silver", "severity": "error",
                "status": out_status, "observed": f"{rate:.1%} ({new_quarantined} of {new_rows})",
                "expected": f"<= {C.QUARANTINE_WARN:.0%} (fails above {C.QUARANTINE_FAIL:.0%})",
                "detail": "Share of tonight's rows that broke a cleaning rule"})
    nulls = one("""SELECT COUNT(*) FROM silver_shipments_next WHERE shipment_ref IS NULL OR customer_code IS NULL
                   OR route_code IS NULL OR vehicle_id IS NULL OR booking_date IS NULL""")
    add("not null: shipment keys", "silver", "error", nulls == 0, nulls, 0)
    dups = one("SELECT COUNT(*) - COUNT(DISTINCT shipment_ref) FROM silver_shipments_next")
    add("unique: shipment_ref", "silver", "error", dups == 0, dups, 0,
        f"{stats['duplicates_removed']} re-exported bookings merged (latest export kept)")
    bad = one(f"SELECT COUNT(*) FROM silver_shipments_next WHERE distance_km <= 0 OR distance_km > {C.DISTANCE_MAX_KM}")
    add("range: distance_km", "silver", "error", bad == 0, bad, f"0 outside 0-{C.DISTANCE_MAX_KM} km")
    add("imputed distances", "silver", "warn", True, stats["distance_imputed"], "reported",
        "Missing distances filled with the route's standard distance")

    # Gold.
    delivered = one("SELECT COUNT(*) FROM silver_shipments_next WHERE status = 'Delivered'")
    gold_rows = one("SELECT COUNT(*) FROM gold_shipment_profit_next")
    add("completeness: delivered shipments in gold", "gold", "error", delivered == gold_rows,
        gold_rows, delivered, "Every delivered silver shipment must have a profit row")
    fuel_in = one("SELECT COALESCE(SUM(amount_bwp), 0) FROM silver_fuel_next") or 0
    fuel_out = (one("SELECT COALESCE(SUM(fuel_cost), 0) FROM gold_shipment_profit_next") or 0) + \
               (one("SELECT COALESCE(SUM(fuel_bwp), 0) FROM gold_unallocated_fuel_next") or 0)
    add("reconciliation: fuel spend", "gold", "error", abs(fuel_in - fuel_out) < 0.01,
        f"P {fuel_out:,.2f}", f"P {fuel_in:,.2f}", "Allocated + unallocated fuel = fuel-card total")
    outliers = one("SELECT COUNT(*) FROM gold_shipment_profit_next WHERE margin < -1.5 * revenue OR margin > 0.8 * revenue")
    add("range: margin %", "gold", "warn", outliers == 0, outliers, "0 shipments outside -150% to 80%")

    # Freshness: each bookings file should hold bookings for its own batch date.
    stale = []
    for f in bfs:
        latest = one(f"""SELECT MAX(s.booking_date) FROM silver_shipments_next s
                         JOIN bronze_records b ON b.id = s.bronze_id WHERE b.file_id = {int(f['id'])}""")
        if latest != f["batch_date"]:
            stale.append(f"{f['file_name']}: latest booking {latest or 'none'}")
    if bfs:
        add("freshness: bookings", "silver", "warn", not stale, f"{len(bfs) - len(stale)} of {len(bfs)} files current",
            "latest booking = batch date", "; ".join(stale))
    return out


# ---------------------------------------------------------------------------- orchestration
def _write_frame(engine, name: str, df: pd.DataFrame) -> None:
    df.to_sql(name, engine, if_exists="replace", index=False)


def run_pipeline(engine, data_dir: Path, trigger: str) -> dict:
    with LOCK:
        timings: dict[str, int] = {}
        with engine.begin() as cx:
            run_id = cx.execute(insert(runs).values(trigger=trigger, status="running",
                                                    started_at=now())).inserted_primary_key[0]
        try:
            t0 = time.perf_counter()
            new_ids = ingest(engine, data_dir, run_id)
            timings["ingest"] = int((time.perf_counter() - t0) * 1000)
            with engine.connect() as cx:
                new_files = [dict(r._mapping) for r in cx.execute(select(files).where(files.c.id.in_(new_ids)))]
                accepted = [r.id for r in cx.execute(select(files.c.id).where(files.c.status == "accepted"))]
            if not new_ids:
                return _finish(engine, run_id, "nothing_new", timings, "No new files in landing.", [], {})

            schema_bad = {f["id"] for f in new_files
                          if any(c not in json.loads(f["columns"]) for c in C.REQUIRED_COLUMNS[f["source"]])}
            usable = accepted + [i for i in new_ids if i not in schema_bad]

            t0 = time.perf_counter()
            frames, q = build_silver(engine, usable)
            stats = frames.pop("_stats").iloc[0].to_dict()
            for name, df in frames.items():
                _write_frame(engine, name + "_next", df)
            timings["silver"] = int((time.perf_counter() - t0) * 1000)

            with engine.connect() as cx:
                new_bronze = {r.id for r in cx.execute(select(bronze.c.id).where(bronze.c.file_id.in_(new_ids)))}
            new_rows = len(new_bronze)
            new_q = sum(1 for e in q if e["bronze_id"] in new_bronze)

            t0 = time.perf_counter()
            with engine.begin() as cx:
                for n in GOLD:
                    cx.execute(text(f"DROP TABLE IF EXISTS {n}_next"))
                build_gold(cx)
            timings["gold"] = int((time.perf_counter() - t0) * 1000)

            t0 = time.perf_counter()
            with engine.begin() as cx:
                results = run_checks(cx, run_id, new_files, new_rows, new_q, stats)
                cx.execute(insert(checks), results)
                if q:
                    cx.execute(insert(quarantine), [{"run_id": run_id, **e} for e in q])
            timings["checks"] = int((time.perf_counter() - t0) * 1000)

            failed = [r for r in results if r["status"] == "fail"]
            counts = {"files_in": len(new_ids), "rows_bronze_new": new_rows,
                      "rows_silver": int(len(frames["silver_shipments"])), "rows_quarantined": len(q),
                      "rows_quarantined_new": new_q}
            batch_dates = sorted({f["batch_date"] for f in new_files})
            t0 = time.perf_counter()
            with engine.begin() as cx:
                if failed:
                    cx.execute(update(files).where(files.c.id.in_(new_ids)).values(status="rejected"))
                    for n in SILVER + GOLD:
                        cx.execute(text(f"DROP TABLE IF EXISTS {n}_next"))
                else:
                    cx.execute(update(files).where(files.c.id.in_(new_ids)).values(status="accepted"))
                    for n in SILVER + GOLD:
                        cx.execute(text(f"DROP TABLE IF EXISTS {n}"))
                        cx.execute(text(f"ALTER TABLE {n}_next RENAME TO {n}"))
                    _set_state(cx, "published_run", run_id)
            timings["publish"] = int((time.perf_counter() - t0) * 1000)
            if not failed:
                with engine.connect() as cx:
                    counts["rows_gold"] = cx.execute(text("SELECT COUNT(*) FROM gold_shipment_profit")).scalar()
            msg = (f"Rejected: {len(failed)} check(s) failed ({', '.join(r['name'] for r in failed)}). "
                   "The dashboard still shows the last good run." if failed else "Published to gold.")
            return _finish(engine, run_id, "rejected" if failed else "published", timings, msg,
                           batch_dates, counts)
        except Exception as e:  # recorded on the run, then re-raised for the API to report
            _finish(engine, run_id, "error", timings, f"{type(e).__name__}: {e}", [], {})
            raise


def _finish(engine, run_id, status, timings, message, batch_dates, counts) -> dict:
    with engine.begin() as cx:
        cx.execute(update(runs).where(runs.c.id == run_id).values(
            status=status, finished_at=now(), stage_ms=json.dumps(timings), message=message,
            batch_dates=", ".join(batch_dates) if len(batch_dates) <= 3 else
            f"{batch_dates[0]} to {batch_dates[-1]} ({len(batch_dates)} nights)", **counts))
        return dict(cx.execute(select(runs).where(runs.c.id == run_id)).one()._mapping)


def latest_batch_index(engine) -> int:
    with engine.connect() as cx:
        d = cx.execute(select(files.c.batch_date).order_by(files.c.batch_date.desc()).limit(1)).scalar()
    if d is None:
        return -1
    return (date.fromisoformat(d) - C.HISTORY_START).days
