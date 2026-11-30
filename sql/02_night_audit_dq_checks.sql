-- =============================================================================
-- 02_night_audit_dq_checks.sql
-- Deterministic data-quality gate between the Night Audit landing facts and the
-- Power BI semantic layer (DuckDB dialect).
-- Author: Ernesto Wendling
--
-- vw_night_audit_dq_exceptions returns one row per exception:
--   rule_code        stable identifier, safe to alert on
--   severity         BLOCKER  = record is excluded from or distorts the KPIs
--                    WARNING  = record is reported but still included
--   source_table     landing fact the exception was raised on
--   record_id        audit_id / pos_batch_id, or hotel_id|date for night-level rules
--   date_key, hotel_id
--   exception_detail human-readable evidence for the property accountant
--
-- An empty view means the close is clean and the model can be refreshed.
-- =============================================================================
CREATE OR REPLACE VIEW vw_night_audit_dq_exceptions AS

-- DQ_01: market segment code not mapped in dim_market_segment.
-- Effect: room nights fall into a blank segment and drop out of ADR.
SELECT
    'DQ_01_INVALID_SEGMENT'                                   AS rule_code,
    'WARNING'                                                 AS severity,
    'fact_night_audit_rooms'                                  AS source_table,
    CAST(f.audit_id AS VARCHAR)                               AS record_id,
    f.date_key                                                AS date_key,
    f.hotel_id                                                AS hotel_id,
    'Unmapped segment_code=' || f.segment_code
        || ', rooms_sold=' || CAST(f.rooms_sold AS VARCHAR)   AS exception_detail
FROM fact_night_audit_rooms AS f
LEFT JOIN dim_market_segment AS s
       ON s.segment_code = f.segment_code
WHERE s.segment_code IS NULL

UNION ALL

-- DQ_02: paid segment sold rooms without revenue (rate code posted at zero,
-- missing room charge routing, or a comp booked on a paid segment).
SELECT
    'DQ_02_PAID_ZERO_ADR'                                     AS rule_code,
    'WARNING'                                                 AS severity,
    'fact_night_audit_rooms'                                  AS source_table,
    CAST(f.audit_id AS VARCHAR)                               AS record_id,
    f.date_key                                                AS date_key,
    f.hotel_id                                                AS hotel_id,
    'Paid segment ' || f.segment_code
        || ' with rooms_sold=' || CAST(f.rooms_sold AS VARCHAR)
        || ' and room_revenue_chf='
        || CAST(f.room_revenue_chf AS VARCHAR)                AS exception_detail
FROM fact_night_audit_rooms AS f
INNER JOIN dim_market_segment AS s
        ON s.segment_code = f.segment_code
WHERE s.is_paid_segment
  AND f.rooms_sold > 0
  AND f.room_revenue_chf <= 0

UNION ALL

-- DQ_03: rooms sold for the night exceed sellable inventory
-- (total_rooms - ooo_rooms). Typical causes: duplicate audit load, day-use
-- rooms counted as room nights, or a stale room count in dim_hotel.
SELECT
    'DQ_03_CAPACITY_BREACH'                                   AS rule_code,
    'BLOCKER'                                                 AS severity,
    'fact_night_audit_rooms'                                  AS source_table,
    c.hotel_id || '|' || CAST(c.date_key AS VARCHAR)          AS record_id,
    c.date_key                                                AS date_key,
    c.hotel_id                                                AS hotel_id,
    'rooms_sold=' || CAST(c.rooms_sold AS VARCHAR)
        || ' exceeds sellable rooms='
        || CAST(c.total_rooms - c.ooo_rooms AS VARCHAR)       AS exception_detail
FROM (
    SELECT
        f.date_key,
        f.hotel_id,
        h.total_rooms,
        SUM(f.rooms_sold) AS rooms_sold,
        MAX(f.ooo_rooms)  AS ooo_rooms
    FROM fact_night_audit_rooms AS f
    INNER JOIN dim_hotel AS h
            ON h.hotel_id = f.hotel_id
    GROUP BY f.date_key, f.hotel_id, h.total_rooms
) AS c
WHERE c.rooms_sold > c.total_rooms - c.ooo_rooms

UNION ALL

-- DQ_04: night audit not posted. Reported once per hotel night. Every segment
-- row of that night is withheld from vw_daily_property_kpis.
SELECT
    'DQ_04_UNPOSTED_AUDIT'                                    AS rule_code,
    'BLOCKER'                                                 AS severity,
    'fact_night_audit_rooms'                                  AS source_table,
    u.hotel_id || '|' || CAST(u.date_key AS VARCHAR)          AS record_id,
    u.date_key                                                AS date_key,
    u.hotel_id                                                AS hotel_id,
    'audit_status=' || u.audit_status
        || ', segment rows withheld='
        || CAST(u.row_count AS VARCHAR)                       AS exception_detail
FROM (
    SELECT
        f.date_key,
        f.hotel_id,
        MIN(f.audit_status) AS audit_status,
        COUNT(*)            AS row_count
    FROM fact_night_audit_rooms AS f
    WHERE f.audit_status <> 'POSTED'
    GROUP BY f.date_key, f.hotel_id
) AS u

UNION ALL

-- DQ_05: POS batch still open at day close. Its revenue is withheld from
-- TRevPAR until the outlet settles the batch.
SELECT
    'DQ_05_OPEN_POS_BATCH'                                    AS rule_code,
    'BLOCKER'                                                 AS severity,
    'fact_pos_fb'                                             AS source_table,
    CAST(p.pos_batch_id AS VARCHAR)                           AS record_id,
    p.date_key                                                AS date_key,
    p.hotel_id                                                AS hotel_id,
    'Open batch for outlet ' || p.outlet_type
        || ', fb_revenue_chf withheld='
        || CAST(p.fb_revenue_chf AS VARCHAR)                  AS exception_detail
FROM fact_pos_fb AS p
WHERE p.batch_closed = FALSE;
