"""Blanc Freight: freight profitability pipeline demo. API + static front end."""
import json
import os
import shutil
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import inspect, select, text

from . import config as C
from . import generator as G
from . import pipeline as P
from .db import bronze, checks, files, make_engine, quarantine, runs

DATA_DIR = Path(os.getenv("DATA_DIR", "./data"))
FRONTEND = Path(__file__).resolve().parent.parent / "frontend"
engine = make_engine()


def bootstrap(force: bool = False) -> None:
    """Create tables; on an empty database, write the seeded history and run the backfill."""
    if force:
        P.drop_all(engine)
        shutil.rmtree(DATA_DIR / "landing", ignore_errors=True)
    P.init_db(engine)
    with engine.connect() as cx:
        has_runs = cx.execute(select(runs.c.id).limit(1)).first() is not None
    if not has_runs:
        G.write_history(DATA_DIR)
        P.run_pipeline(engine, DATA_DIR, "backfill" if not force else "reset")


@asynccontextmanager
async def lifespan(_app):
    bootstrap()
    yield


app = FastAPI(title="Blanc Freight - profitability pipeline demo", lifespan=lifespan)


def rows(sql: str, **params) -> list[dict]:
    with engine.connect() as cx:
        return [dict(r._mapping) for r in cx.execute(text(sql), params)]


def gold_ready() -> bool:
    return "gold_shipment_profit" in inspect(engine).get_table_names()


DIMS = {
    "route": ("g.route_code", "dr.origin || ' to ' || dr.destination", "JOIN dim_route dr ON dr.route_code = g.route_code"),
    "customer": ("g.customer_code", "dc.customer_name", "JOIN dim_customer dc ON dc.customer_code = g.customer_code"),
    "vehicle": ("g.vehicle_id", "dv.vehicle_type", "JOIN dim_vehicle dv ON dv.vehicle_id = g.vehicle_id"),
    "month": ("g.month", "g.month", ""),
    "lane": ("g.customer_code || ' / ' || g.route_code", "dc.customer_name || ', ' || dr.origin || ' to ' || dr.destination",
             "JOIN dim_customer dc ON dc.customer_code = g.customer_code JOIN dim_route dr ON dr.route_code = g.route_code"),
}
MEASURES = """COUNT(*) AS shipments, SUM(g.distance_km) AS km, SUM(g.revenue) AS revenue,
    SUM(g.fuel_cost) AS fuel_cost, SUM(g.driver_cost) AS driver_cost, SUM(g.toll_cost) AS toll_cost,
    SUM(g.handling_cost) AS handling_cost, SUM(g.vehicle_fixed_cost) AS vehicle_fixed_cost,
    SUM(g.total_cost) AS total_cost, SUM(g.margin) AS margin"""


def _filters(start, end, customer, route, vehicle):
    where, params = ["1 = 1"], {}
    for col, val in (("customer_code", customer), ("route_code", route), ("vehicle_id", vehicle)):
        if val:
            where.append(f"g.{col} = :{col}")
            params[col] = val
    if start:
        where.append("g.booking_date >= :start"); params["start"] = start
    if end:
        where.append("g.booking_date <= :end"); params["end"] = end
    return " AND ".join(where), params


def _ratios(r: dict) -> dict:
    rev, km = r.get("revenue") or 0, r.get("km") or 0
    r["margin_pct"] = (r["margin"] / rev) if rev else None
    r["cost_per_km"] = (r["total_cost"] / km) if km else None
    r["revenue_per_km"] = (rev / km) if km else None
    return r


@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/api/meta")
def meta_info():
    pub = P.state(engine, "published_run")
    published = rows("SELECT * FROM pipeline_runs WHERE id = :i", i=int(pub))[0] if pub else None
    rng = rows("SELECT MIN(booking_date) AS first, MAX(booking_date) AS last FROM gold_shipment_profit")[0] if gold_ready() else {}
    return {
        "published_run": published, "data_from": rng.get("first"), "data_to": rng.get("last"),
        "next_batch_date": G.batch_date(P.latest_batch_index(engine) + 1).isoformat(),
        "extra_nights_left": C.HISTORY_DAYS + C.MAX_EXTRA_NIGHTS - (P.latest_batch_index(engine) + 1),
        "customers": rows("SELECT customer_code AS code, customer_name AS name FROM dim_customer ORDER BY 1"),
        "routes": rows("SELECT route_code AS code, origin || ' to ' || destination AS name, default_km, toll_bwp FROM dim_route ORDER BY 1"),
        "vehicles": rows("SELECT vehicle_id AS code, vehicle_type AS name, fixed_cost_per_km, litres_per_km, tank_litres FROM dim_vehicle ORDER BY 1"),
        "assumptions": {"fx_to_bwp": C.FX_TO_BWP, "fuel_price_local": C.FUEL_PRICE,
                        "driver_cost_per_km": C.DRIVER_COST_PER_KM,
                        "handling_cost_per_minute": C.HANDLING_COST_PER_MINUTE},
        "definitions": [{"name": n, "definition": d} for n, d in C.KPI_DEFINITIONS],
    }


@app.get("/api/overview")
def overview(start: str | None = None, end: str | None = None, customer: str | None = None,
             route: str | None = None, vehicle: str | None = None):
    if not gold_ready():
        raise HTTPException(503, "No published data yet")
    where, params = _filters(start, end, customer, route, vehicle)
    tot = _ratios(rows(f"SELECT {MEASURES} FROM gold_shipment_profit g WHERE {where}", **params)[0])
    uw, up = ["1 = 1"], {}
    if vehicle:
        uw.append("vehicle_id = :vehicle"); up["vehicle"] = vehicle
    if start:
        uw.append("day >= :start"); up["start"] = start
    if end:
        uw.append("day <= :end"); up["end"] = end
    unalloc = rows(f"SELECT COALESCE(SUM(fuel_bwp), 0) AS v, COUNT(*) AS n FROM gold_unallocated_fuel WHERE {' AND '.join(uw)}", **up)[0]
    tot["unallocated_fuel"] = unalloc["v"] if not (customer or route) else None
    tot["unallocated_fuel_days"] = unalloc["n"] if not (customer or route) else None
    trend = [_ratios(r) for r in rows(
        f"SELECT g.booking_date AS day, {MEASURES} FROM gold_shipment_profit g WHERE {where} GROUP BY g.booking_date ORDER BY 1",
        **params)]
    return {"totals": tot, "daily": trend}


@app.get("/api/profit/{dim}")
def profit_by(dim: str, start: str | None = None, end: str | None = None, customer: str | None = None,
              route: str | None = None, vehicle: str | None = None):
    if dim not in DIMS:
        raise HTTPException(404, f"Unknown dimension; use one of {', '.join(DIMS)}")
    if not gold_ready():
        raise HTTPException(503, "No published data yet")
    key, label, join = DIMS[dim]
    where, params = _filters(start, end, customer, route, vehicle)
    out = rows(f"""SELECT {key} AS key, {label} AS label, {MEASURES}
                   FROM gold_shipment_profit g {join} WHERE {where}
                   GROUP BY {key}, {label}""", **params)
    out = [_ratios(r) for r in out]
    return sorted(out, key=lambda r: r["key"]) if dim == "month" else sorted(out, key=lambda r: r["margin_pct"] or 0)


@app.get("/api/shipments")
def shipments(start: str | None = None, end: str | None = None, customer: str | None = None,
              route: str | None = None, vehicle: str | None = None, q: str | None = None,
              sort: str = Query("margin_pct", pattern="^(margin_pct|margin|revenue|booking_date)$"),
              limit: int = Query(100, ge=1, le=500)):
    if not gold_ready():
        raise HTTPException(503, "No published data yet")
    where, params = _filters(start, end, customer, route, vehicle)
    if q:
        where += " AND g.shipment_ref LIKE :q"; params["q"] = f"%{q.strip().upper()}%"
    order = {"margin_pct": "g.margin / g.revenue ASC", "margin": "g.margin ASC", "revenue": "g.revenue DESC",
             "booking_date": "g.booking_date DESC, g.shipment_ref"}[sort]
    out = rows(f"SELECT g.* FROM gold_shipment_profit g WHERE {where} ORDER BY {order} LIMIT {int(limit)}", **params)
    for r in out:
        r["margin_pct"] = r["margin"] / r["revenue"] if r["revenue"] else None
    return out


@app.get("/api/lineage/{shipment_ref}")
def lineage(shipment_ref: str):
    """Trace one gold row back to the exact source rows (file and row number) it came from."""
    ref = shipment_ref.strip().upper()
    gold = rows("SELECT * FROM gold_shipment_profit WHERE shipment_ref = :r", r=ref) if gold_ready() else []
    silver = rows("SELECT * FROM silver_shipments WHERE shipment_ref = :r", r=ref) if gold_ready() else []
    src = """SELECT b.id AS bronze_id, b.source, b.source_row, b.payload, f.file_name, f.batch_date, f.status AS file_status
             FROM bronze_records b JOIN landing_files f ON f.id = b.file_id"""
    versions = rows(f"{src} WHERE b.record_key = :r AND b.source = 'bookings' ORDER BY b.id", r=ref)
    pub = P.state(engine, "published_run")
    qrules = {r["bronze_id"]: r for r in rows(
        "SELECT bronze_id, rule, detail FROM quarantine WHERE run_id = :run", run=int(pub or 0))}
    used = silver[0]["bronze_id"] if silver else None
    for v in versions:
        v["payload"] = json.loads(v["payload"])
        v["used"] = v["bronze_id"] == used
        v["quarantined"] = qrules.get(v["bronze_id"])
    if not versions:
        raise HTTPException(404, "No such shipment in any source file")
    out = {"shipment_ref": ref, "gold": gold[0] if gold else None, "silver": silver[0] if silver else None,
           "booking_versions": versions, "fuel": [], "handling": None, "rate": None}
    if gold:
        g = gold[0]
        vd = rows("SELECT km, shipments FROM gold_vehicle_day WHERE vehicle_id = :v AND day = :d",
                  v=g["vehicle_id"], d=g["booking_date"])[0]
        out["fuel_share"] = {"vehicle_day_km": vd["km"], "vehicle_day_shipments": vd["shipments"],
                             "share": g["distance_km"] / vd["km"]}
        out["fuel"] = rows(f"""SELECT s.txn_id, s.litres, s.amount_local, s.currency, s.amount_bwp, x.source_row, x.file_name
                               FROM silver_fuel s JOIN ({src}) x ON x.bronze_id = s.bronze_id
                               WHERE s.vehicle_id = :v AND s.txn_date = :d ORDER BY s.txn_id""",
                           v=g["vehicle_id"], d=g["booking_date"])
        h = rows(f"""SELECT s.*, x.source_row, x.file_name FROM silver_handling s
                     JOIN ({src}) x ON x.bronze_id = s.bronze_id WHERE s.shipment_ref = :r""", r=ref)
        out["handling"] = h[0] if h else None
        rt = rows(f"""SELECT s.*, x.source_row, x.file_name FROM silver_rates s
                      JOIN ({src}) x ON x.bronze_id = s.bronze_id
                      WHERE s.customer_code = :c AND s.route_code = :rt AND s.valid_from = :vf""",
                  c=g["customer_code"], rt=g["route_code"], vf=g["rate_valid_from"])
        out["rate"] = rt[0] if rt else None
    return out


@app.get("/api/runs")
def list_runs():
    out = rows("SELECT * FROM pipeline_runs ORDER BY id DESC LIMIT 50")
    for r in out:
        r["stage_ms"] = json.loads(r["stage_ms"] or "{}")
    return out


@app.get("/api/runs/{run_id}")
def get_run(run_id: int):
    r = rows("SELECT * FROM pipeline_runs WHERE id = :i", i=run_id)
    if not r:
        raise HTTPException(404, "No such run")
    r = r[0]
    r["stage_ms"] = json.loads(r["stage_ms"] or "{}")
    r["checks"] = rows("SELECT name, layer, severity, status, observed, expected, detail FROM check_results WHERE run_id = :i ORDER BY id", i=run_id)
    r["files"] = rows("SELECT file_name, source, batch_date, rows, status FROM landing_files WHERE run_id = :i ORDER BY id", i=run_id)
    r["quarantine_by_rule"] = rows("""SELECT q.source, q.rule, COUNT(*) AS n FROM quarantine q
                                      JOIN bronze_records b ON b.id = q.bronze_id JOIN landing_files f ON f.id = b.file_id
                                      WHERE q.run_id = :i AND f.run_id = :i GROUP BY q.source, q.rule ORDER BY 3 DESC""", i=run_id)
    return r


@app.get("/api/quarantine")
def get_quarantine(run_id: int | None = None, source: str | None = None, limit: int = Query(200, ge=1, le=1000)):
    run_id = run_id or int(P.state(engine, "published_run") or 0)
    where, params = "q.run_id = :run", {"run": run_id}
    if source:
        where += " AND q.source = :source"; params["source"] = source
    out = rows(f"""SELECT q.source, q.record_key, q.rule, q.detail, b.source_row, b.payload, f.file_name, f.batch_date
                   FROM quarantine q JOIN bronze_records b ON b.id = q.bronze_id JOIN landing_files f ON f.id = b.file_id
                   WHERE {where} ORDER BY f.batch_date DESC, q.id LIMIT {int(limit)}""", **params)
    for r in out:
        r["payload"] = json.loads(r["payload"])
    summary = rows(f"SELECT q.source, q.rule, COUNT(*) AS n FROM quarantine q WHERE {where} GROUP BY q.source, q.rule ORDER BY 3 DESC", **params)
    return {"run_id": run_id, "summary": summary, "rows": out}


@app.get("/api/sources")
def sources():
    return rows("""SELECT batch_date, source, file_name, rows, status, run_id FROM landing_files
                   ORDER BY batch_date DESC, source LIMIT 120""")


class NightIn(BaseModel):
    mode: str = "clean"   # clean | bad


@app.post("/api/pipeline/next-night")
def next_night(body: NightIn):
    if body.mode not in ("clean", "bad"):
        raise HTTPException(422, "mode must be clean or bad")
    with P.LOCK:   # one night at a time, even if the button is pressed twice
        idx = P.latest_batch_index(engine) + 1
        if idx >= C.HISTORY_DAYS + C.MAX_EXTRA_NIGHTS:
            raise HTTPException(409, "Demo limit reached; reset the demo to start again")
        G.write_batch(DATA_DIR, idx, bad=body.mode == "bad")
        run = P.run_pipeline(engine, DATA_DIR, "next_night_bad" if body.mode == "bad" else "next_night")
    return get_run(run["id"])


@app.post("/api/demo/reset")
def reset():
    with P.LOCK:
        bootstrap(force=True)
    return {"ok": True}


@app.get("/")
def index():
    return FileResponse(FRONTEND / "index.html")


app.mount("/static", StaticFiles(directory=FRONTEND), name="static")
