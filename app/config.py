"""Reference data and cost assumptions for the demo.

EVERYTHING HERE IS SYNTHETIC. Company names are fictional. Distances are rough
approximations used only to make the demo look plausible. Fuel prices, FX
rates, toll/border fees and cost rates are illustrative assumptions, not market
data. Replace them with a client's real reference data in a real build.
"""
from datetime import date

HISTORY_START = date(2026, 9, 1)   # first nightly batch in the seeded history
HISTORY_DAYS = 61                  # 1 Sep to 31 Oct 2026
RATE_CHANGE_DAY = 30               # day index on which a revised rate card arrives
MAX_EXTRA_NIGHTS = 45              # cap on "run next night" before a reset is needed
SEED = 20260901

# Illustrative fixed conversion rates to Botswana pula (BWP). Not market rates.
FX_TO_BWP = {"BWP": 1.0, "ZAR": 0.75, "ZMW": 0.52}
# Illustrative pump prices per litre, in local currency.
FUEL_PRICE = {"BWP": 14.2, "ZAR": 22.5, "ZMW": 29.0}

DRIVER_COST_PER_KM = 3.20          # BWP, wages + allowances spread per km
HANDLING_COST_PER_MINUTE = 2.50    # BWP, warehouse labour + equipment

# code: (origin, destination, approx km, tolls + border fees BWP, fuel currency at destination)
ROUTES = {
    "GBE-LOB": ("Gaborone", "Lobatse", 70, 0, "BWP"),
    "GBE-PLK": ("Gaborone", "Palapye", 270, 0, "BWP"),
    "GBE-JNB": ("Gaborone", "Johannesburg", 360, 650, "ZAR"),
    "GBE-FRW": ("Gaborone", "Francistown", 435, 0, "BWP"),
    "FRW-KAZ": ("Francistown", "Kazungula", 490, 0, "BWP"),
    "GBE-MUB": ("Gaborone", "Maun", 830, 0, "BWP"),
    "FRW-LUN": ("Francistown", "Lusaka", 970, 1450, "ZMW"),
}
ORIGIN_DC = {"Gaborone": "GBE-DC", "Francistown": "FRW-DC"}

# Fictional customers.
CUSTOMERS = {
    "KFF": "Kalahari Fresh Foods",
    "OBS": "Okavango Building Supplies",
    "TMN": "Tswelelo Mining Services",
    "CHB": "Chobe Beverages",
    "SAC": "Serowe Agro Co-op",
    "LPD": "Limpopo Pharma Distributors",
}

# vehicle: (type, litres per km, fixed cost per km BWP, tank litres, fuel card number)
VEHICLES = {
    "TRK-01": ("Rigid 8t", 0.24, 2.10, 300, "7001-0001"),
    "TRK-02": ("Rigid 8t", 0.25, 2.10, 300, "7001-0002"),
    "TRK-03": ("Rigid 14t", 0.30, 2.60, 400, "7001-0003"),
    "TRK-04": ("Rigid 14t", 0.31, 2.60, 400, "7001-0004"),
    "TRK-05": ("Truck-trailer 34t", 0.38, 3.40, 600, "7001-0005"),
    "TRK-06": ("Truck-trailer 34t", 0.39, 3.40, 600, "7001-0006"),
    "TRK-07": ("Truck-trailer 34t", 0.37, 3.40, 600, "7001-0007"),
    "TRK-08": ("Interlink 56t", 0.45, 4.10, 800, "7001-0008"),
    "TRK-09": ("Interlink 56t", 0.46, 4.10, 800, "7001-0009"),
    "TRK-10": ("Rigid 14t", 0.30, 2.60, 400, "7001-0010"),
}
CARD_TO_VEHICLE = {v[4]: k for k, v in VEHICLES.items()}

# Customer lanes: (customer, route) -> (rate per km BWP, minimum charge BWP, fuel surcharge %)
# FRW-LUN for SAC is deliberately under-priced so the demo has a loss-making lane to find.
LANES = {
    ("KFF", "GBE-LOB"): (17.5, 1300, 8),
    ("KFF", "GBE-FRW"): (14.0, 4300, 8),
    ("KFF", "GBE-JNB"): (16.5, 5000, 10),
    ("OBS", "GBE-PLK"): (13.0, 2900, 6),
    ("OBS", "GBE-MUB"): (12.5, 8600, 6),
    ("TMN", "FRW-KAZ"): (15.0, 6500, 9),
    ("TMN", "FRW-LUN"): (16.0, 13000, 12),
    ("CHB", "GBE-JNB"): (14.5, 4700, 10),
    ("CHB", "FRW-KAZ"): (13.5, 5800, 8),
    ("SAC", "GBE-PLK"): (11.5, 2500, 5),
    ("SAC", "FRW-LUN"): (11.8, 9000, 5),
    ("LPD", "GBE-JNB"): (18.5, 5800, 10),
    ("LPD", "GBE-FRW"): (16.0, 5000, 8),
}
# Revised rates that arrive on RATE_CHANGE_DAY (a mid-period price increase).
RATE_REVISIONS = {
    ("KFF", "GBE-JNB"): (17.5, 5200, 10),
    ("TMN", "FRW-LUN"): (17.5, 13700, 12),
    ("CHB", "GBE-JNB"): (15.5, 4900, 10),
}

# Required columns per source export. A missing column fails the schema check.
REQUIRED_COLUMNS = {
    "bookings": ["shipment_ref", "booking_date", "customer_code", "route_code", "vehicle_id",
                 "pallets", "weight_kg", "distance_km", "status", "exported_at"],
    "fuel": ["txn_id", "txn_time", "card_no", "litres", "amount", "currency", "station_country"],
    "warehouse": ["shipment_ref", "warehouse", "pallets_handled", "handling_minutes", "recorded_at"],
    "rates": ["Customer", "Lane", "Rate / km (BWP)", "Minimum charge (BWP)", "Fuel surcharge %", "Valid from"],
}

# Data quality thresholds.
QUARANTINE_WARN = 0.05   # share of a run's new rows sent to quarantine
QUARANTINE_FAIL = 0.20
DISTANCE_MAX_KM = 1500

KPI_DEFINITIONS = [
    ("Revenue", "max(minimum charge, rate per km x distance) x (1 + fuel surcharge %), using the rate card valid on the booking date. Delivered shipments only."),
    ("Fuel cost", "Each vehicle's fuel-card spend for the day, converted to BWP, shared across that vehicle's shipments that day in proportion to distance. Spend on days with no shipment is reported as unallocated fuel, not hidden."),
    ("Driver cost", "Distance x driver cost per km."),
    ("Tolls and border fees", "Fixed fee per route."),
    ("Handling cost", "Warehouse handling minutes x handling cost per minute."),
    ("Vehicle fixed cost", "Distance x the vehicle's fixed cost per km (finance, insurance, maintenance)."),
    ("Margin", "Revenue minus all five cost lines. Margin % = margin / revenue."),
    ("Cost per km", "Total cost / total distance for the shipments in view."),
]
