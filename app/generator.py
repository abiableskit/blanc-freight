"""Synthetic source-system exports, written the way real exports tend to arrive: messy.

Each nightly batch is a folder of files under DATA_DIR/landing/<date>/:
  bookings_<date>.csv   transport management system export
  fuel_<date>.csv       fuel-card provider export (mixed currencies)
  warehouse_<date>.csv  warehouse handling records
  rates_<date>.xlsx     customer rate card (only on days a rate card is issued)

Known problems are injected on purpose so the pipeline has something to catch:
mixed date formats, stray whitespace and lower-case codes, thousands separators,
currency symbols in amounts, missing distances, re-exported (duplicate) bookings,
negative distances, unknown customer codes, fuel litres typed with an extra zero,
and warehouse records that point at no booking. A "bad" batch adds a renamed column
and a high share of broken rows, which the quality checks are expected to reject.

Output is fully determined by the day index and config.SEED.
"""
import csv
import random
from datetime import date, datetime, timedelta
from pathlib import Path

from openpyxl import Workbook

from . import config as C


def batch_date(day_idx: int) -> date:
    return C.HISTORY_START + timedelta(days=day_idx)


def _rng(day_idx: int, salt: str) -> random.Random:
    return random.Random(f"{C.SEED}-{day_idx}-{salt}")


def day_plan(day_idx: int) -> list[dict]:
    """The true shipments for a day, before any export mess is added."""
    rng = _rng(day_idx, "plan")
    d = batch_date(day_idx)
    lanes = list(C.LANES.keys())
    weights = [3 if r in ("GBE-JNB", "GBE-FRW", "GBE-PLK") else 2 for _, r in lanes]
    out = []
    n = 0
    for vid, (vtype, lpk, _fixed, _tank, _card) in C.VEHICLES.items():
        if rng.random() > 0.78:          # vehicle idle today
            continue
        cust, route = rng.choices(lanes, weights)[0]
        km_true = C.ROUTES[route][2] * rng.uniform(0.97, 1.06)
        n += 1
        pallets = rng.randint(4, 12) if "Rigid" in vtype else rng.randint(14, 30)
        out.append({
            "shipment_ref": f"SH{d:%y%m%d}-{n:03d}",
            "booking_date": d,
            "customer_code": cust,
            "route_code": route,
            "vehicle_id": vid,
            "pallets": pallets,
            "weight_kg": pallets * rng.randint(380, 900),
            "distance_km": round(km_true, 1),
            "status": "Cancelled" if rng.random() < 0.04 else "Delivered",
            "litres_per_km": lpk * rng.uniform(0.92, 1.12),
        })
    return out


def _fmt_date(d: date, rng: random.Random) -> str:
    r = rng.random()
    if r < 0.70:
        return d.isoformat()
    if r < 0.90:
        return d.strftime("%d/%m/%Y")
    return d.strftime("%d %b %Y")


def _fmt_code(code: str, rng: random.Random) -> str:
    r = rng.random()
    if r < 0.06:
        return f" {code.lower()} "
    if r < 0.10:
        return code.lower()
    return code


def _fmt_money(amount: float, currency: str, rng: random.Random) -> str:
    symbol = {"BWP": "P", "ZAR": "R", "ZMW": "K"}[currency]
    r = rng.random()
    if r < 0.5:
        return f"{amount:.2f}"
    if r < 0.8:
        return f"{amount:,.2f}"
    return f"{symbol} {amount:,.2f}"


def write_batch(data_dir: Path, day_idx: int, bad: bool = False) -> list[Path]:
    d = batch_date(day_idx)
    folder = Path(data_dir) / "landing" / d.isoformat()
    folder.mkdir(parents=True, exist_ok=True)
    rng = _rng(day_idx, "mess" + ("-bad" if bad else ""))
    plan = day_plan(day_idx)
    written = []
    # A clean night carries at most one injected defect (two rows if it cascades), so the
    # quarantine-rate check passes on normal nights and fails only on a bad batch.
    budget = [1]

    def defect() -> bool:
        if bad:
            return True
        if budget[0] > 0:
            budget[0] -= 1
            return True
        return False

    # ---- bookings -------------------------------------------------------------
    rows = []
    export_ts = datetime.combine(d, datetime.min.time()) + timedelta(hours=23, minutes=30)
    for s in plan:
        dist = f"{s['distance_km']}"
        cust = _fmt_code(s["customer_code"], rng)
        r = rng.random()
        if r < 0.03:
            dist = ""                                   # missing: imputed from route default
        elif r < 0.04 and defect():
            dist = f"-{s['distance_km']}"               # sign error: quarantined
        elif 0.04 <= r < 0.05 and defect():
            cust = "KFX"                                # unknown customer: quarantined
        if bad and rng.random() < 0.7:
            dist = "0" if rng.random() < 0.5 else f"-{s['distance_km']}"
            cust = "ZZZ" if rng.random() < 0.5 else cust
        rows.append({
            "shipment_ref": s["shipment_ref"],
            "booking_date": _fmt_date(d, rng),
            "customer_code": cust,
            "route_code": _fmt_code(s["route_code"], rng),
            "vehicle_id": s["vehicle_id"],
            "pallets": s["pallets"],
            "weight_kg": f"{s['weight_kg']:,}" if rng.random() < 0.4 else s["weight_kg"],
            "distance_km": dist,
            "status": s["status"] if rng.random() < 0.8 else s["status"].upper(),
            "exported_at": export_ts.isoformat(timespec="seconds"),
        })
    # Re-export of a few of yesterday's bookings with a corrected pallet count.
    if day_idx > 0:
        for s in day_plan(day_idx - 1):
            if _rng(day_idx, s["shipment_ref"]).random() < 0.12:
                rows.append({
                    "shipment_ref": s["shipment_ref"],
                    "booking_date": s["booking_date"].isoformat(),
                    "customer_code": s["customer_code"],
                    "route_code": s["route_code"],
                    "vehicle_id": s["vehicle_id"],
                    "pallets": s["pallets"],
                    "weight_kg": s["weight_kg"],
                    "distance_km": s["distance_km"],
                    "status": s["status"],
                    "exported_at": export_ts.isoformat(timespec="seconds"),
                })
    written.append(_write_csv(folder / f"bookings_{d}.csv", rows))

    # ---- fuel cards -----------------------------------------------------------
    rows = []
    t = 0
    for s in plan:
        if s["status"] != "Delivered":
            continue
        vid = s["vehicle_id"]
        card = C.VEHICLES[vid][4]
        litres_total = s["distance_km"] * s["litres_per_km"]
        dest_ccy = C.ROUTES[s["route_code"]][4]
        fills = [("BWP", "BW", litres_total)] if dest_ccy == "BWP" else [
            ("BWP", "BW", litres_total * 0.55),
            (dest_ccy, {"ZAR": "ZA", "ZMW": "ZM"}[dest_ccy], litres_total * 0.45),
        ]
        for ccy, country, litres in fills:
            t += 1
            litres = round(litres, 1)
            amount = litres * C.FUEL_PRICE[ccy] * rng.uniform(0.98, 1.03)
            shown_litres = litres
            if rng.random() < 0.01 and defect():
                shown_litres = round(litres * 10, 1)    # extra zero typed: quarantined
            rows.append({
                "txn_id": f"FC{d:%y%m%d}{t:04d}",
                "txn_time": f"{d.isoformat()} {rng.randint(5, 20):02d}:{rng.randint(0, 59):02d}",
                "card_no": card,
                "litres": shown_litres,
                "amount": _fmt_money(amount, ccy, rng),
                "currency": "USD" if bad and rng.random() < 0.5 else ccy,   # bad batch: unmapped currency
                "station_country": country,
            })
    # A top-up on a vehicle that did not run today: shows up as unallocated fuel.
    idle = [v for v in C.VEHICLES if v not in {s["vehicle_id"] for s in plan}]
    if idle and rng.random() < 0.5:
        v = rng.choice(idle)
        t += 1
        litres = round(rng.uniform(40, 120), 1)
        rows.append({
            "txn_id": f"FC{d:%y%m%d}{t:04d}", "txn_time": f"{d.isoformat()} 07:15",
            "card_no": C.VEHICLES[v][4], "litres": litres,
            "amount": f"{litres * C.FUEL_PRICE['BWP']:.2f}", "currency": "BWP", "station_country": "BW",
        })
    written.append(_write_csv(folder / f"fuel_{d}.csv", rows))

    # ---- warehouse handling ---------------------------------------------------
    rows = []
    for s in plan:
        if s["status"] != "Delivered":
            continue
        origin = C.ROUTES[s["route_code"]][0]
        rows.append({
            "shipment_ref": s["shipment_ref"],
            "warehouse": C.ORIGIN_DC[origin],
            "pallets_handled": s["pallets"],
            "handling_minutes": round(s["pallets"] * rng.uniform(3.0, 5.5)),
            "recorded_at": f"{d.isoformat()} {rng.randint(4, 9):02d}:{rng.randint(0, 59):02d}",
        })
    if rng.random() < 0.15 and defect():
        rows.append({"shipment_ref": f"SH{d:%y%m%d}-9{rng.randint(10, 99)}", "warehouse": "GBE-DC",
                     "pallets_handled": 6, "handling_minutes": 25,
                     "recorded_at": f"{d.isoformat()} 06:00"})       # orphan: quarantined
    if bad:
        for r in rows:
            r["shipment_reference"] = r.pop("shipment_ref")          # schema drift
    written.append(_write_csv(folder / f"warehouse_{d}.csv", rows))

    # ---- rate card ------------------------------------------------------------
    if day_idx == 0:
        written.append(_write_rates(folder / f"rates_{d}.xlsx", C.LANES, d))
    elif day_idx == C.RATE_CHANGE_DAY:
        written.append(_write_rates(folder / f"rates_{d}.xlsx", C.RATE_REVISIONS, d))
    return written


def _write_csv(path: Path, rows: list[dict]) -> Path:
    fields = []
    for r in rows:
        for k in r:
            if k not in fields:
                fields.append(k)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    return path


def _write_rates(path: Path, lanes: dict, valid_from: date) -> Path:
    """An Excel rate card laid out for people, not machines: title rows, notes, a footer."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Rate card"
    ws.append(["Blanc Freight (fictional) - customer rate card"])
    ws.append([f"Issued {valid_from:%d %B %Y}. Synthetic demo data."])
    ws.append([])
    ws.append(C.REQUIRED_COLUMNS["rates"])
    for (cust, route), (rate, minimum, surcharge) in lanes.items():
        ws.append([cust, route, rate, minimum, surcharge, valid_from.strftime("%d/%m/%Y")])
    ws.append([])
    ws.append(["Rates exclude VAT. Fuel surcharge applies to the line-haul charge."])
    wb.save(path)
    return path


def write_history(data_dir: Path) -> None:
    for i in range(C.HISTORY_DAYS):
        write_batch(data_dir, i)
