# hospitality-powerbi-revenue-analytics

[![CI](https://github.com/ernestowendling/hospitality-powerbi-revenue-analytics/actions/workflows/ci.yml/badge.svg)](https://github.com/ernestowendling/hospitality-powerbi-revenue-analytics/actions/workflows/ci.yml)

Revenue analytics for a multi-property Swiss hotel portfolio: franchise city hotels, an extended stay residence and an independent full-service hotel with F&B.

**The problem.** Night Audit data (PMS and POS daily close) reaches the report with unposted audits, open POS batches and unmapped segment codes. RevPAR then changes between Monday and Tuesday and nobody can say why.

**The design.** Raw ingestion is separated from the Power BI semantic layer by a deterministic SQL gate. Only trusted records reach the KPIs, every withheld record is listed with its evidence, and the DAX and model definition are version-controlled next to the SQL they depend on.

```
PMS night audit ─┐                      ┌─ vw_daily_property_kpis ──┐
POS daily close ─┼─► star schema ─► DQ gate                         ├─► Power BI (DAX + TMDL)
Budget ──────────┘    (DuckDB)          └─ vw_night_audit_dq_exceptions ┘
```

## Star schema

```
                         ┌──────────────────────┐
                         │       dim_date       │
                         │ date_key (PK)        │
                         │ year, quarter, month │
                         │ iso_week, is_weekend │
                         └──────────┬───────────┘
                                    │ 1
          ┌─────────────────────────┼──────────────────────────┐
          │ *                       │ *                        │ *
┌─────────┴──────────┐  ┌───────────┴────────────┐  ┌──────────┴─────────┐
│    fact_pos_fb     │  │ fact_night_audit_rooms │  │ fact_budget_daily  │
│ pos_batch_id (PK)  │  │ audit_id (PK)          │  │ date_key, hotel_id │
│ outlet_type        │  │ rooms_sold, ooo_rooms  │  │ budget_rooms_sold  │
│ covers             │  │ room_revenue_chf       │  │ budget_room_rev_chf│
│ fb_revenue_chf     │  │ audit_status           │  │ budget_fb_rev_chf  │
│ batch_closed       │  │ segment_code           │  └──────────┬─────────┘
└─────────┬──────────┘  └─────┬────────────┬─────┘             │ *
          │ *                 │ *          │ *                 │
          │                   │            │ 1                 │
          │                   │   ┌────────┴───────────┐       │
          │                   │   │ dim_market_segment │       │
          │                   │   │ segment_code (PK)  │       │
          │                   │   │ segment_group      │       │
          │                   │   │ is_paid_segment    │       │
          │                   │   └────────────────────┘       │
          │ 1                 │ 1                              │ 1
          └───────────────────┼────────────────────────────────┘
                   ┌──────────┴───────────┐
                   │      dim_hotel       │
                   │ hotel_id (PK)        │
                   │ city, canton         │
                   │ operating_model      │
                   │ total_rooms          │
                   └──────────────────────┘
```

All relationships are one-to-many and single-direction, dimension to fact. `fact_night_audit_rooms.segment_code` has no enforced foreign key on purpose: unmapped PMS codes must land so the gate can report them.

| Fact | Grain |
|---|---|
| `fact_night_audit_rooms` | business date × hotel × market segment |
| `fact_pos_fb` | POS batch (business date × hotel × outlet) |
| `fact_budget_daily` | business date × hotel |

## KPI definitions

Amounts are net CHF. Room KPIs use posted audits only, F&B KPIs use closed POS batches only.

| KPI | Formula |
|---|---|
| Available Rooms | `total_rooms − ooo_rooms` |
| Occupancy % | `Rooms Sold ÷ Available Rooms` |
| ADR | `Paid Room Revenue ÷ Paid Rooms Sold` (complimentary and house use excluded) |
| RevPAR | `Total Room Revenue ÷ Available Rooms` |
| TRevPAR | `(Total Room Revenue + F&B Revenue) ÷ Available Rooms` |
| F&B Capture Rate | `F&B Covers ÷ Rooms Sold` (covers per occupied room night) |
| F&B Spend per Cover | `F&B Revenue ÷ F&B Covers` |

The same definitions are implemented twice and reconcile by construction: in SQL (`vw_daily_property_kpis`) and in DAX (`powerbi/measures.dax`).

## Night Audit DQ gate

`vw_night_audit_dq_exceptions` returns one row per exception. An empty view is a clean close.

| Rule | Severity | Catches | Effect on KPIs |
|---|---|---|---|
| `DQ_01_INVALID_SEGMENT` | Warning | Segment code not mapped in `dim_market_segment` | Counted in occupancy, excluded from ADR |
| `DQ_02_PAID_ZERO_ADR` | Warning | Paid segment with rooms sold and revenue ≤ 0 | Included, dilutes ADR |
| `DQ_03_CAPACITY_BREACH` | Blocker | Rooms sold > `total_rooms − ooo_rooms` | Occupancy above 100 % |
| `DQ_04_UNPOSTED_AUDIT` | Blocker | `audit_status <> 'POSTED'` | Hotel night withheld |
| `DQ_05_OPEN_POS_BATCH` | Blocker | `batch_closed = FALSE` | Batch revenue withheld from TRevPAR |

## Quick start

```bash
git clone https://github.com/ernestowendling/hospitality-powerbi-revenue-analytics.git
cd hospitality-powerbi-revenue-analytics
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt

python src/generate_and_validate.py    # build, validate, export CSVs to data/star_schema/
pytest -v
```

`--strict` makes the script exit with status 1 when the gate reports exceptions, for use in a scheduled load.

The run generates 2025-01-01 to 2026-11-30 for four properties, plants four defects and prints what the gate caught:

```
Night Audit DQ gate: 4 exception(s)
            rule_code severity        record_id   date_key hotel_id                                      exception_detail
DQ_01_INVALID_SEGMENT  WARNING            13366 2026-03-14    ZRH01              Unmapped segment_code=DAY, rooms_sold=33
  DQ_02_PAID_ZERO_ADR  WARNING            16063 2026-06-09    GVA01  Paid segment COR with rooms_sold=30 and room_revenue_chf=0.00
 DQ_04_UNPOSTED_AUDIT  BLOCKER BRN01|2026-09-21 2026-09-21    BRN01         audit_status=PENDING, segment rows withheld=8
 DQ_05_OPEN_POS_BATCH  BLOCKER             5501 2026-10-31    BSL01  Open batch for outlet RESTAURANT, fb_revenue_chf withheld=5177.51
```

2026 YTD from the trusted view:

| Property | Model | Rooms | Occupancy | ADR | RevPAR | TRevPAR |
|---|---|---:|---:|---:|---:|---:|
| City Hotel Zurich West | Franchise | 197 | 73.5 % | 213.18 | 151.94 | 169.83 |
| City Hotel Geneva Lake | Franchise | 140 | 71.3 % | 237.54 | 164.09 | 181.41 |
| Aare Residence Bern | Extended Stay | 85 | 83.1 % | 161.30 | 129.94 | 135.09 |
| Rheinufer Boutique Hotel Basel | Independent | 52 | 69.8 % | 269.28 | 181.93 | 326.40 |

## Power BI semantic layer

1. Load the seven CSVs from `data/star_schema/` (six star schema tables plus `dq_night_audit_exceptions`).
2. Apply the relationships and the `de-CH` culture from `powerbi/model_tmdl_excerpt.tmdl`, and mark `dim_date` as the date table.
3. Paste `powerbi/measures.dax` into DAX query view, run the smoke test, then update the model.

The library holds 31 measures: rooms, F&B and total property KPIs, segment mix (`ALLSELECTED`), year-on-year and YTD (`SAMEPERIODLASTYEAR`, `TOTALYTD`), budget variance, and two data-quality measures so the report shows what the gate withheld.

## Repository layout

```
sql/01_star_schema_ddl.sql          dimensions, facts, vw_daily_property_kpis
sql/02_night_audit_dq_checks.sql    vw_night_audit_dq_exceptions (5 rules)
powerbi/measures.dax                measure library (DAX query view script)
powerbi/model_tmdl_excerpt.tmdl     culture, tables, relationships
src/generate_and_validate.py        generator, loader, gate runner, CSV export
tests/test_dq_pipeline.py           gate, KPI and export tests
.github/workflows/ci.yml            Python 3.11 and 3.12
data/star_schema/                   generated CSVs (not committed)
```

## Data

All data is synthetic and seeded, so every run is identical. Property names are fictional. No guest, reservation or commercial data from any real hotel is used.

## Author

Ernesto Wendling · [github.com/ernestowendling](https://github.com/ernestowendling) · tech@ernestowendling.ch
