"""Tests for the Night Audit data-quality gate and the KPI view.

Author: Ernesto Wendling
"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import generate_and_validate as pipeline  # noqa: E402

EXPECTED_RULES = {anomaly.rule_code for anomaly in pipeline.INJECTED_ANOMALIES}


def _iso(value) -> str:
    """Normalise a date, timestamp or string to YYYY-MM-DD."""
    return str(value)[:10]


@pytest.fixture(scope="module")
def frames():
    return pipeline.generate_frames()


@pytest.fixture(scope="module")
def con(frames):
    connection = pipeline.build_database(frames)
    yield connection
    connection.close()


@pytest.fixture(scope="module")
def exceptions(con) -> pd.DataFrame:
    return pipeline.dq_exceptions(con)


@pytest.fixture(scope="module")
def daily_kpis(con) -> pd.DataFrame:
    return con.execute("SELECT * FROM vw_daily_property_kpis").df()


# ---------------------------------------------------------------------------
# Load integrity
# ---------------------------------------------------------------------------
def test_star_schema_is_fully_loaded(con, frames):
    for table in pipeline.STAR_TABLES:
        loaded = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        assert loaded == len(frames[table]) > 0, table


def test_fact_date_range_and_properties(con):
    first, last, hotels = con.execute(
        "SELECT MIN(date_key), MAX(date_key), COUNT(DISTINCT hotel_id) FROM fact_night_audit_rooms"
    ).fetchone()
    assert _iso(first) == "2025-01-01"
    assert _iso(last) == "2026-11-30"
    assert hotels == 4


def test_room_inventory_matches_portfolio(con):
    rooms = dict(con.execute("SELECT city, total_rooms FROM dim_hotel").fetchall())
    assert rooms == {"Zurich": 197, "Basel": 52, "Bern": 85, "Geneva": 140}


def test_generation_is_deterministic(frames):
    again = pipeline.generate_frames()
    for table in pipeline.STAR_TABLES:
        pd.testing.assert_frame_equal(frames[table], again[table])


# ---------------------------------------------------------------------------
# DQ gate: the four injected anomalies
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "anomaly", pipeline.INJECTED_ANOMALIES, ids=[a.rule_code for a in pipeline.INJECTED_ANOMALIES]
)
def test_injected_anomaly_is_detected(con, anomaly):
    hits = con.execute(
        """
        SELECT COUNT(*)
        FROM vw_night_audit_dq_exceptions
        WHERE rule_code = ? AND hotel_id = ? AND date_key = ?
        """,
        [anomaly.rule_code, anomaly.hotel_id, anomaly.business_date],
    ).fetchone()[0]
    assert hits == 1, f"{anomaly.rule_code} not raised exactly once for {anomaly.hotel_id}"


def test_gate_reports_only_the_injected_anomalies(exceptions):
    assert len(exceptions) == len(pipeline.INJECTED_ANOMALIES) == 4
    assert set(exceptions["rule_code"]) == EXPECTED_RULES
    expected_keys = {(a.rule_code, a.hotel_id, a.business_date.isoformat()) for a in pipeline.INJECTED_ANOMALIES}
    actual_keys = {
        (row.rule_code, row.hotel_id, _iso(row.date_key)) for row in exceptions.itertuples(index=False)
    }
    assert actual_keys == expected_keys


def test_exception_severity_and_evidence(exceptions):
    severity = dict(zip(exceptions["rule_code"], exceptions["severity"]))
    assert severity["DQ_01_INVALID_SEGMENT"] == "WARNING"
    assert severity["DQ_02_PAID_ZERO_ADR"] == "WARNING"
    assert severity["DQ_04_UNPOSTED_AUDIT"] == "BLOCKER"
    assert severity["DQ_05_OPEN_POS_BATCH"] == "BLOCKER"
    detail = dict(zip(exceptions["rule_code"], exceptions["exception_detail"]))
    assert pipeline.UNMAPPED_SEGMENT_CODE in detail["DQ_01_INVALID_SEGMENT"]
    assert "PENDING" in detail["DQ_04_UNPOSTED_AUDIT"]
    assert "RESTAURANT" in detail["DQ_05_OPEN_POS_BATCH"]


def test_clean_close_raises_no_exceptions():
    clean = pipeline.build_database(pipeline.generate_frames(inject_anomalies=False))
    try:
        assert pipeline.dq_exceptions(clean).empty
    finally:
        clean.close()


def test_capacity_breach_rule_fires_on_oversold_night():
    """DQ_03 is not part of the injected set, so it is proven with its own scenario."""
    frames = pipeline.generate_frames(inject_anomalies=False)
    rooms = frames["fact_night_audit_rooms"]
    target_date = date(2026, 5, 20)
    mask = (
        (rooms["hotel_id"] == "BSL01")
        & (rooms["date_key"] == pd.Timestamp(target_date))
        & (rooms["segment_code"] == "TRA")
    )
    assert mask.sum() == 1
    rooms.loc[mask, "rooms_sold"] = 60  # property has 52 rooms

    oversold = pipeline.build_database(frames)
    try:
        flagged = pipeline.dq_exceptions(oversold)
    finally:
        oversold.close()
    assert list(flagged["rule_code"]) == ["DQ_03_CAPACITY_BREACH"]
    assert flagged.iloc[0]["hotel_id"] == "BSL01"
    assert _iso(flagged.iloc[0]["date_key"]) == target_date.isoformat()
    assert flagged.iloc[0]["severity"] == "BLOCKER"


# ---------------------------------------------------------------------------
# KPI view: trusted records only
# ---------------------------------------------------------------------------
def test_unposted_audit_night_is_excluded_from_kpis(con):
    unposted = next(a for a in pipeline.INJECTED_ANOMALIES if a.rule_code == "DQ_04_UNPOSTED_AUDIT")
    rows = con.execute(
        "SELECT COUNT(*) FROM vw_daily_property_kpis WHERE hotel_id = ? AND date_key = ?",
        [unposted.hotel_id, unposted.business_date],
    ).fetchone()[0]
    assert rows == 0


def test_open_pos_batch_revenue_is_excluded_from_kpis(con):
    open_batch = next(a for a in pipeline.INJECTED_ANOMALIES if a.rule_code == "DQ_05_OPEN_POS_BATCH")
    params = [open_batch.hotel_id, open_batch.business_date]
    in_view = con.execute(
        "SELECT fb_revenue_chf FROM vw_daily_property_kpis WHERE hotel_id = ? AND date_key = ?", params
    ).fetchone()[0]
    closed, total = con.execute(
        """
        SELECT
            SUM(CASE WHEN batch_closed THEN fb_revenue_chf ELSE 0 END),
            SUM(fb_revenue_chf)
        FROM fact_pos_fb
        WHERE hotel_id = ? AND date_key = ?
        """,
        params,
    ).fetchone()
    assert float(in_view) == pytest.approx(float(closed))
    assert float(closed) < float(total)


def test_view_has_one_row_per_posted_hotel_night(con, daily_kpis):
    expected = con.execute(
        """
        SELECT COUNT(*) FROM (
            SELECT DISTINCT date_key, hotel_id
            FROM fact_night_audit_rooms
            WHERE audit_status = 'POSTED'
        ) AS posted
        """
    ).fetchone()[0]
    assert len(daily_kpis) == expected
    assert not daily_kpis.duplicated(subset=["date_key", "hotel_id"]).any()


def test_daily_kpis_are_within_realistic_bounds(daily_kpis):
    assert daily_kpis["occupancy_pct"].between(0.20, 1.00).all()
    assert daily_kpis["adr_chf"].between(100, 450).all()
    assert (daily_kpis["revpar_chf"] > 0).all()
    assert (daily_kpis["revpar_chf"] <= daily_kpis["adr_chf"] * 1.05).all()
    assert (daily_kpis["trevpar_chf"] >= daily_kpis["revpar_chf"]).all()
    assert (daily_kpis["rooms_sold"] <= daily_kpis["available_rooms"]).all()
    assert (daily_kpis["paid_rooms_sold"] <= daily_kpis["rooms_sold"]).all()


def test_kpi_formulas_reconcile(daily_kpis):
    occupancy = daily_kpis["rooms_sold"] / daily_kpis["available_rooms"]
    revpar = daily_kpis["room_revenue_chf"] / daily_kpis["available_rooms"]
    trevpar = (daily_kpis["room_revenue_chf"] + daily_kpis["fb_revenue_chf"]) / daily_kpis["available_rooms"]
    adr = daily_kpis["paid_room_revenue_chf"] / daily_kpis["paid_rooms_sold"]
    assert (daily_kpis["occupancy_pct"] - occupancy).abs().max() < 0.0001
    assert (daily_kpis["revpar_chf"] - revpar).abs().max() < 0.01
    assert (daily_kpis["trevpar_chf"] - trevpar).abs().max() < 0.01
    assert (daily_kpis["adr_chf"] - adr).abs().max() < 0.01


def test_ytd_summary_reflects_operating_models(con):
    by_hotel = pipeline.kpi_summary(con, 2026).set_index("hotel_name")
    assert len(by_hotel) == 4
    assert by_hotel["occupancy_pct"].between(55, 92).all()
    assert by_hotel["adr_chf"].between(120, 320).all()
    basel = by_hotel.loc["Rheinufer Boutique Hotel Basel"]
    bern = by_hotel.loc["Aare Residence Bern"]
    # Full-service independent: F&B lifts TRevPAR well above RevPAR.
    assert basel["trevpar_chf"] > basel["revpar_chf"] * 1.4
    # Extended stay: highest occupancy, lowest rate, marginal F&B.
    assert bern["occupancy_pct"] == by_hotel["occupancy_pct"].max()
    assert bern["adr_chf"] == by_hotel["adr_chf"].min()
    assert bern["trevpar_chf"] < bern["revpar_chf"] * 1.1


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------
def test_export_writes_star_schema_csvs(con, frames, tmp_path):
    written = pipeline.export_star_schema(con, tmp_path)
    names = {path.name for path in written}
    assert names == {f"{table}.csv" for table in pipeline.STAR_TABLES} | {"dq_night_audit_exceptions.csv"}
    for table in pipeline.STAR_TABLES:
        exported = pd.read_csv(tmp_path / f"{table}.csv")
        assert list(exported.columns) == list(frames[table].columns)
        assert len(exported) == len(frames[table])
    assert len(pd.read_csv(tmp_path / "dq_night_audit_exceptions.csv")) == 4
