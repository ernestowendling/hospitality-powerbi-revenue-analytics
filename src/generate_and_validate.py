"""Night Audit generator and data-quality gate for a Swiss hotel portfolio.

Builds a deterministic, synthetic daily close (PMS room audit, POS F&B batches,
budget) for four properties, loads it into an in-memory DuckDB star schema,
runs the SQL data-quality gate and prints the KPIs the Power BI model reports.

Run as a script to also export the star schema to data/star_schema/ as CSV:

    python src/generate_and_validate.py

Author: Ernesto Wendling
"""

from __future__ import annotations

import argparse
import math
import random
import sys
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import duckdb
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
SQL_DIR = REPO_ROOT / "sql"
EXPORT_DIR = REPO_ROOT / "data" / "star_schema"

FACT_START = date(2025, 1, 1)
FACT_END = date(2026, 11, 30)
CALENDAR_END = date(2026, 12, 31)  # date table covers full calendar years
SEED = 20250101

# Load order respects the foreign keys declared in sql/01_star_schema_ddl.sql.
STAR_TABLES = (
    "dim_hotel",
    "dim_date",
    "dim_market_segment",
    "fact_night_audit_rooms",
    "fact_pos_fb",
    "fact_budget_daily",
)
DQ_VIEW = "vw_night_audit_dq_exceptions"
DQ_EXPORT_NAME = "dq_night_audit_exceptions"


# ---------------------------------------------------------------------------
# Reference data
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class HotelProfile:
    hotel_id: str
    hotel_name: str
    city: str
    canton: str
    operating_model: str
    total_rooms: int
    base_occupancy: float
    base_rate_chf: float


HOTELS = (
    HotelProfile("ZRH01", "City Hotel Zurich West", "Zurich", "ZH", "Franchise", 197, 0.74, 212.0),
    HotelProfile("BSL01", "Rheinufer Boutique Hotel Basel", "Basel", "BS", "Independent", 52, 0.70, 258.0),
    HotelProfile("BRN01", "Aare Residence Bern", "Bern", "BE", "Extended Stay", 85, 0.82, 164.0),
    HotelProfile("GVA01", "City Hotel Geneva Lake", "Geneva", "GE", "Franchise", 140, 0.72, 236.0),
)

# segment_code, segment_name, segment_group, is_paid_segment
SEGMENTS = (
    ("TRA", "Transient Retail", "Transient", True),
    ("COR", "Corporate Negotiated", "Transient", True),
    ("OTA", "Online Travel Agency", "Transient", True),
    ("GRP", "Group and Events", "Group", True),
    ("WHL", "Wholesale and Tour Operator", "Contract", True),
    ("LTS", "Long Stay", "Contract", True),
    ("COMP", "Complimentary", "Non-Revenue", False),
    ("HSE", "House Use", "Non-Revenue", False),
)
PAID_SEGMENTS = {code for code, _, _, is_paid in SEGMENTS if is_paid}

SEGMENT_MIX = {
    "Franchise": {"TRA": 0.20, "COR": 0.30, "OTA": 0.24, "GRP": 0.13, "WHL": 0.08, "LTS": 0.02, "COMP": 0.02, "HSE": 0.01},
    "Independent": {"TRA": 0.34, "COR": 0.20, "OTA": 0.26, "GRP": 0.10, "WHL": 0.04, "LTS": 0.02, "COMP": 0.03, "HSE": 0.01},
    "Extended Stay": {"TRA": 0.08, "COR": 0.22, "OTA": 0.12, "GRP": 0.02, "WHL": 0.01, "LTS": 0.52, "COMP": 0.02, "HSE": 0.01},
}

# Rate relative to the property's base rate.
SEGMENT_RATE_INDEX = {"TRA": 1.12, "COR": 0.98, "OTA": 1.04, "GRP": 0.86, "WHL": 0.74, "LTS": 0.70}
EXTENDED_STAY_LTS_INDEX = 0.90

# Swiss city demand: soft winter, strong May-June and September-October.
MONTH_DEMAND = {1: 0.82, 2: 0.88, 3: 0.97, 4: 0.98, 5: 1.06, 6: 1.10, 7: 1.02, 8: 1.02, 9: 1.12, 10: 1.06, 11: 0.98, 12: 0.88}
# Monday = 0. City hotels peak mid-week, extended stay is flat.
DOW_DEMAND_CITY = (0.95, 1.06, 1.08, 1.04, 0.96, 0.93, 0.82)
DOW_DEMAND_EXTENDED = (1.00, 1.01, 1.01, 1.01, 1.00, 0.98, 0.97)

YEAR_OCCUPANCY_GROWTH = {2025: 1.000, 2026: 1.015}
YEAR_RATE_GROWTH = {2025: 1.000, 2026: 1.030}

# Budgeted F&B revenue per occupied room night, by operating model.
BUDGET_FB_PER_OCCUPIED_ROOM = {"Franchise": 24.0, "Independent": 205.0, "Extended Stay": 6.2}
BUDGET_BLENDED_RATE_INDEX = 0.96
BUDGET_STRETCH = 1.02


@dataclass(frozen=True)
class InjectedAnomaly:
    rule_code: str
    hotel_id: str
    business_date: date
    description: str


# Four defects planted in otherwise clean data so the DQ gate has something to
# catch. DQ_03_CAPACITY_BREACH is not planted: the generator caps rooms sold at
# sellable inventory, and the rule is exercised separately in the tests.
INJECTED_ANOMALIES = (
    InjectedAnomaly("DQ_01_INVALID_SEGMENT", "ZRH01", date(2026, 3, 14), "OTA rows posted under unmapped PMS code DAY"),
    InjectedAnomaly("DQ_02_PAID_ZERO_ADR", "GVA01", date(2026, 6, 9), "Corporate room nights posted with zero revenue"),
    InjectedAnomaly("DQ_04_UNPOSTED_AUDIT", "BRN01", date(2026, 9, 21), "Night audit left in PENDING status"),
    InjectedAnomaly("DQ_05_OPEN_POS_BATCH", "BSL01", date(2026, 10, 31), "Restaurant POS batch not closed"),
)
UNMAPPED_SEGMENT_CODE = "DAY"


# ---------------------------------------------------------------------------
# Generation helpers
# ---------------------------------------------------------------------------
def _daterange(start: date, end: date) -> list[date]:
    return [start + timedelta(days=offset) for offset in range((end - start).days + 1)]


def _demand_factor(hotel: HotelProfile, day: date) -> float:
    """Seasonality x day-of-week x local event uplift, without noise."""
    dow = DOW_DEMAND_EXTENDED if hotel.operating_model == "Extended Stay" else DOW_DEMAND_CITY
    factor = MONTH_DEMAND[day.month] * dow[day.weekday()]
    if hotel.city == "Basel" and day.month == 6 and 15 <= day.day <= 21:
        factor *= 1.25  # mid-June fair week compression
    return factor


def _rate_factor(day: date, demand: float) -> float:
    """Rates follow demand, but less than proportionally."""
    return (1.0 + (demand - 1.0) * 0.6) * YEAR_RATE_GROWTH[day.year]


def _allocate(total: int, weights: dict[str, float], rng: random.Random) -> dict[str, int]:
    """Split an integer total across keys by noisy weights (largest remainder)."""
    noisy = {key: weight * rng.uniform(0.7, 1.3) for key, weight in weights.items()}
    scale = total / sum(noisy.values())
    raw = {key: value * scale for key, value in noisy.items()}
    allocation = {key: math.floor(value) for key, value in raw.items()}
    shortfall = total - sum(allocation.values())
    by_remainder = sorted(raw, key=lambda key: raw[key] - allocation[key], reverse=True)
    for key in by_remainder[:shortfall]:
        allocation[key] += 1
    return allocation


def _build_dim_date() -> pd.DataFrame:
    rows = []
    for day in _daterange(FACT_START, CALENDAR_END):
        rows.append(
            {
                "date_key": day,
                "year_num": day.year,
                "quarter_num": (day.month - 1) // 3 + 1,
                "month_num": day.month,
                "month_name": day.strftime("%B"),
                "iso_week": day.isocalendar()[1],
                "day_of_week": day.isoweekday(),
                "is_weekend": day.isoweekday() in (5, 6),  # Friday and Saturday nights
            }
        )
    return pd.DataFrame(rows)


def _fb_batches(hotel: HotelProfile, day: date, rooms_sold: int, rng: random.Random) -> list[tuple[str, int, float]]:
    """Return (outlet_type, covers, revenue) per POS batch for one hotel day."""
    model = hotel.operating_model
    weekend_trade = 1.25 if day.weekday() in (4, 5) else 1.0
    batches: list[tuple[str, int, float]] = []

    guests_per_room = 1.15 if model == "Extended Stay" else 1.35
    capture = {"Franchise": 0.55, "Independent": 0.70, "Extended Stay": 0.30}[model]
    breakfast_check = {"Franchise": 26.0, "Independent": 34.0, "Extended Stay": 18.0}[model]
    covers = max(1, round(rooms_sold * guests_per_room * capture * rng.uniform(0.9, 1.1)))
    batches.append(("BREAKFAST", covers, covers * breakfast_check * rng.uniform(0.95, 1.05)))

    if model == "Franchise":
        covers = max(1, round(rooms_sold * 0.22 * weekend_trade * rng.uniform(0.8, 1.2)))
        batches.append(("BAR", covers, covers * 21.0 * rng.uniform(0.9, 1.1)))

    if model == "Independent":
        covers = max(1, round((rooms_sold * 0.5 + 25 * weekend_trade) * rng.uniform(0.85, 1.15)))
        batches.append(("BAR", covers, covers * 24.0 * rng.uniform(0.9, 1.1)))
        covers = max(1, round((48 * weekend_trade + rooms_sold * 0.25) * rng.uniform(0.85, 1.15)))
        batches.append(("RESTAURANT", covers, covers * 68.0 * rng.uniform(0.92, 1.08)))
        if rng.random() < 0.22:
            covers = rng.randint(25, 90)
            batches.append(("BANQUET", covers, covers * 98.0 * rng.uniform(0.9, 1.1)))

    return [(outlet, covers, round(revenue, 2)) for outlet, covers, revenue in batches]


def _inject_anomalies(rooms: pd.DataFrame, pos: pd.DataFrame) -> None:
    """Plant the four documented defects in place. Fails loudly if a target row is missing."""
    by_rule = {anomaly.rule_code: anomaly for anomaly in INJECTED_ANOMALIES}

    def room_rows(anomaly: InjectedAnomaly, segment_code: str | None = None) -> pd.Series:
        mask = (rooms["hotel_id"] == anomaly.hotel_id) & (rooms["date_key"] == pd.Timestamp(anomaly.business_date))
        if segment_code is not None:
            mask &= rooms["segment_code"] == segment_code
        if not mask.any():
            raise RuntimeError(f"No target row to inject {anomaly.rule_code}")
        return mask

    rooms.loc[room_rows(by_rule["DQ_01_INVALID_SEGMENT"], "OTA"), "segment_code"] = UNMAPPED_SEGMENT_CODE
    rooms.loc[room_rows(by_rule["DQ_02_PAID_ZERO_ADR"], "COR"), "room_revenue_chf"] = 0.0
    rooms.loc[room_rows(by_rule["DQ_04_UNPOSTED_AUDIT"]), "audit_status"] = "PENDING"

    open_batch = by_rule["DQ_05_OPEN_POS_BATCH"]
    mask = (
        (pos["hotel_id"] == open_batch.hotel_id)
        & (pos["date_key"] == pd.Timestamp(open_batch.business_date))
        & (pos["outlet_type"] == "RESTAURANT")
    )
    if not mask.any():
        raise RuntimeError(f"No target row to inject {open_batch.rule_code}")
    pos.loc[mask, "batch_closed"] = False


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def generate_frames(seed: int = SEED, inject_anomalies: bool = True) -> dict[str, pd.DataFrame]:
    """Generate the six star schema tables as DataFrames, keyed by table name."""
    rng = random.Random(seed)

    dim_hotel = pd.DataFrame(
        [
            {
                "hotel_id": hotel.hotel_id,
                "hotel_name": hotel.hotel_name,
                "city": hotel.city,
                "canton": hotel.canton,
                "operating_model": hotel.operating_model,
                "total_rooms": hotel.total_rooms,
            }
            for hotel in HOTELS
        ]
    )
    dim_market_segment = pd.DataFrame(
        SEGMENTS, columns=["segment_code", "segment_name", "segment_group", "is_paid_segment"]
    )

    room_rows: list[dict] = []
    pos_rows: list[dict] = []
    budget_rows: list[dict] = []

    for day in _daterange(FACT_START, FACT_END):
        for hotel in HOTELS:
            demand = _demand_factor(hotel, day)
            rate_factor = _rate_factor(day, demand)
            expected_occupancy = hotel.base_occupancy * demand * YEAR_OCCUPANCY_GROWTH[day.year]

            # --- Budget: the noise-free expectation with a small stretch ---
            budget_rooms = round(hotel.total_rooms * min(0.97, expected_occupancy))
            budget_rate = hotel.base_rate_chf * BUDGET_BLENDED_RATE_INDEX * rate_factor * BUDGET_STRETCH
            budget_rows.append(
                {
                    "date_key": day,
                    "hotel_id": hotel.hotel_id,
                    "budget_rooms_sold": budget_rooms,
                    "budget_room_rev_chf": round(budget_rooms * budget_rate, 2),
                    "budget_fb_rev_chf": round(budget_rooms * BUDGET_FB_PER_OCCUPIED_ROOM[hotel.operating_model], 2),
                }
            )

            # --- PMS night audit: rooms by market segment ---
            max_ooo = max(1, round(hotel.total_rooms * 0.04))
            ooo_rooms = rng.randint(1, max_ooo) if rng.random() < 0.20 else 0
            sellable = hotel.total_rooms - ooo_rooms
            occupancy = min(0.99, max(0.25, expected_occupancy * rng.uniform(0.90, 1.10)))
            rooms_sold_total = min(sellable, max(1, round(sellable * occupancy)))

            for segment_code, rooms_sold in _allocate(
                rooms_sold_total, SEGMENT_MIX[hotel.operating_model], rng
            ).items():
                if rooms_sold == 0:
                    continue
                revenue = 0.0
                if segment_code in PAID_SEGMENTS:
                    index = SEGMENT_RATE_INDEX[segment_code]
                    if segment_code == "LTS" and hotel.operating_model == "Extended Stay":
                        index = EXTENDED_STAY_LTS_INDEX
                    rate = hotel.base_rate_chf * index * rate_factor * rng.uniform(0.93, 1.07)
                    revenue = round(rooms_sold * rate, 2)
                room_rows.append(
                    {
                        "audit_id": len(room_rows) + 1,
                        "date_key": day,
                        "hotel_id": hotel.hotel_id,
                        "segment_code": segment_code,
                        "rooms_sold": rooms_sold,
                        "ooo_rooms": ooo_rooms,
                        "room_revenue_chf": revenue,
                        "audit_status": "POSTED",
                    }
                )

            # --- POS daily close: one batch per outlet ---
            for outlet_type, covers, revenue in _fb_batches(hotel, day, rooms_sold_total, rng):
                pos_rows.append(
                    {
                        "pos_batch_id": len(pos_rows) + 1,
                        "date_key": day,
                        "hotel_id": hotel.hotel_id,
                        "outlet_type": outlet_type,
                        "covers": covers,
                        "fb_revenue_chf": revenue,
                        "batch_closed": True,
                    }
                )

    frames = {
        "dim_hotel": dim_hotel,
        "dim_date": _build_dim_date(),
        "dim_market_segment": dim_market_segment,
        "fact_night_audit_rooms": pd.DataFrame(room_rows),
        "fact_pos_fb": pd.DataFrame(pos_rows),
        "fact_budget_daily": pd.DataFrame(budget_rows),
    }
    for frame in frames.values():
        if "date_key" in frame.columns:
            frame["date_key"] = pd.to_datetime(frame["date_key"]).astype("datetime64[ns]")

    if inject_anomalies:
        _inject_anomalies(frames["fact_night_audit_rooms"], frames["fact_pos_fb"])
    return frames


def _load_table(con: duckdb.DuckDBPyConnection, table: str, frame: pd.DataFrame) -> None:
    """Insert a DataFrame into an existing table through a registered staging view."""
    staged = frame.copy()
    for column in staged.columns:
        if pd.api.types.is_string_dtype(staged[column]):
            staged[column] = staged[column].astype(object)
    columns = list(staged.columns)
    select_list = ", ".join(
        f"CAST({column} AS DATE)" if column == "date_key" else column for column in columns
    )
    con.register("stg_load", staged)
    try:
        con.execute(f"INSERT INTO {table} ({', '.join(columns)}) SELECT {select_list} FROM stg_load")
    finally:
        con.unregister("stg_load")


def build_database(frames: dict[str, pd.DataFrame] | None = None) -> duckdb.DuckDBPyConnection:
    """Create the star schema in memory, load the frames and attach the DQ gate."""
    if frames is None:
        frames = generate_frames()
    con = duckdb.connect(":memory:")
    con.execute((SQL_DIR / "01_star_schema_ddl.sql").read_text(encoding="utf-8"))
    for table in STAR_TABLES:
        _load_table(con, table, frames[table])
    con.execute((SQL_DIR / "02_night_audit_dq_checks.sql").read_text(encoding="utf-8"))
    return con


def kpi_summary(con: duckdb.DuckDBPyConnection, year: int) -> pd.DataFrame:
    """Year-to-date KPIs per property, aggregated from the trusted daily view."""
    query = """
        SELECT
            k.hotel_name,
            k.operating_model,
            COUNT(*)                                                                AS nights,
            ROUND(100 * CAST(SUM(k.rooms_sold) AS DOUBLE) / SUM(k.available_rooms), 1) AS occupancy_pct,
            ROUND(SUM(k.paid_room_revenue_chf) / SUM(k.paid_rooms_sold), 2)         AS adr_chf,
            ROUND(SUM(k.room_revenue_chf) / SUM(k.available_rooms), 2)              AS revpar_chf,
            ROUND(SUM(k.room_revenue_chf + k.fb_revenue_chf)
                  / SUM(k.available_rooms), 2)                                      AS trevpar_chf,
            ROUND(SUM(k.room_revenue_chf), 0)                                       AS room_revenue_chf,
            ROUND(SUM(k.fb_revenue_chf), 0)                                         AS fb_revenue_chf
        FROM vw_daily_property_kpis AS k
        INNER JOIN dim_date AS d
                ON d.date_key = k.date_key
        WHERE d.year_num = ?
        GROUP BY k.hotel_name, k.operating_model
        ORDER BY k.hotel_name
    """
    summary = con.execute(query, [year]).df()
    for column in ("room_revenue_chf", "fb_revenue_chf"):
        summary[column] = summary[column].astype("int64")
    return summary


def dq_exceptions(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    """All rows currently flagged by the Night Audit DQ gate."""
    query = f"""
        SELECT rule_code, severity, source_table, record_id, date_key, hotel_id, exception_detail
        FROM {DQ_VIEW}
        ORDER BY rule_code, date_key, hotel_id, record_id
    """
    return con.execute(query).df()


def export_star_schema(con: duckdb.DuckDBPyConnection, out_dir: Path = EXPORT_DIR) -> list[Path]:
    """Write each star schema table, plus the DQ exception extract, to CSV."""
    out_dir.mkdir(parents=True, exist_ok=True)
    sources = {table: table for table in STAR_TABLES}
    sources[DQ_EXPORT_NAME] = DQ_VIEW
    written = []
    for name, relation in sources.items():
        target = out_dir / f"{name}.csv"
        escaped = target.as_posix().replace("'", "''")
        con.execute(
            f"COPY (SELECT * FROM {relation} ORDER BY 1, 2) TO '{escaped}' (HEADER, DELIMITER ',')"
        )
        written.append(target)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--strict",
        action="store_true",
        help="exit with status 1 when the DQ gate reports exceptions (for scheduled loads)",
    )
    args = parser.parse_args(argv)

    pd.set_option("display.width", 200)
    pd.set_option("display.max_columns", 20)
    pd.set_option("display.max_colwidth", 80)

    con = build_database()
    try:
        row_counts = {
            table: con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in STAR_TABLES
        }
        print("=" * 100)
        print(f"Night Audit load: {FACT_START.isoformat()} to {FACT_END.isoformat()}, {len(HOTELS)} properties")
        print("=" * 100)
        for table, count in row_counts.items():
            print(f"  {table:<26}{count:>8,} rows")

        print("\n2026 YTD KPI summary (CHF, posted audits and closed POS batches only)")
        print("-" * 100)
        print(kpi_summary(con, 2026).to_string(index=False))

        exceptions = dq_exceptions(con)
        print(f"\nNight Audit DQ gate: {len(exceptions)} exception(s)")
        print("-" * 100)
        if exceptions.empty:
            print("  Clean close. No exceptions.")
        else:
            printable = exceptions.drop(columns=["source_table"]).copy()
            printable["date_key"] = printable["date_key"].astype(str).str.slice(0, 10)
            print(printable.to_string(index=False))

        written = export_star_schema(con)
        print(f"\nExported {len(written)} CSV files to {EXPORT_DIR.relative_to(REPO_ROOT).as_posix()}/")
    finally:
        con.close()

    return 1 if args.strict and not exceptions.empty else 0


if __name__ == "__main__":
    sys.exit(main())
