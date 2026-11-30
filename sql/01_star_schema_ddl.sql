-- =============================================================================
-- 01_star_schema_ddl.sql
-- Star schema for multi-property hotel revenue analytics (DuckDB dialect).
-- Author: Ernesto Wendling
--
-- Grain
--   fact_night_audit_rooms : one row per business date x hotel x market segment
--   fact_pos_fb            : one row per POS batch (business date x hotel x outlet)
--   fact_budget_daily      : one row per business date x hotel
--
-- All monetary amounts are net of VAT and stored in CHF.
-- =============================================================================

-- -----------------------------------------------------------------------------
-- Dimensions
-- -----------------------------------------------------------------------------
CREATE TABLE dim_hotel (
    hotel_id        VARCHAR(8)   NOT NULL PRIMARY KEY,
    hotel_name      VARCHAR(80)  NOT NULL,
    city            VARCHAR(40)  NOT NULL,
    canton          VARCHAR(2)   NOT NULL,
    operating_model VARCHAR(20)  NOT NULL
        CHECK (operating_model IN ('Franchise', 'Extended Stay', 'Independent')),
    total_rooms     INTEGER      NOT NULL CHECK (total_rooms > 0)
);

CREATE TABLE dim_date (
    date_key    DATE        NOT NULL PRIMARY KEY,
    year_num    INTEGER     NOT NULL,
    quarter_num INTEGER     NOT NULL CHECK (quarter_num BETWEEN 1 AND 4),
    month_num   INTEGER     NOT NULL CHECK (month_num BETWEEN 1 AND 12),
    month_name  VARCHAR(12) NOT NULL,
    iso_week    INTEGER     NOT NULL CHECK (iso_week BETWEEN 1 AND 53),
    day_of_week INTEGER     NOT NULL CHECK (day_of_week BETWEEN 1 AND 7),  -- ISO: 1 = Monday
    is_weekend  BOOLEAN     NOT NULL                                       -- Friday and Saturday nights
);

CREATE TABLE dim_market_segment (
    segment_code    VARCHAR(8)  NOT NULL PRIMARY KEY,
    segment_name    VARCHAR(40) NOT NULL,
    segment_group   VARCHAR(20) NOT NULL,
    is_paid_segment BOOLEAN     NOT NULL   -- FALSE for complimentary and house use
);

-- -----------------------------------------------------------------------------
-- Facts
-- -----------------------------------------------------------------------------
-- segment_code carries no foreign key on purpose: the PMS can emit codes that
-- revenue management has not mapped yet. Those rows must land so the DQ gate
-- (DQ_01_INVALID_SEGMENT) can report them instead of the load rejecting them.
--
-- ooo_rooms is a property-night attribute repeated on every segment row of that
-- night. It is semi-additive: aggregate with MAX per date x hotel, never SUM.
CREATE TABLE fact_night_audit_rooms (
    audit_id         INTEGER        NOT NULL PRIMARY KEY,
    date_key         DATE           NOT NULL REFERENCES dim_date (date_key),
    hotel_id         VARCHAR(8)     NOT NULL REFERENCES dim_hotel (hotel_id),
    segment_code     VARCHAR(8)     NOT NULL,
    rooms_sold       INTEGER        NOT NULL CHECK (rooms_sold >= 0),
    ooo_rooms        INTEGER        NOT NULL CHECK (ooo_rooms >= 0),
    room_revenue_chf DECIMAL(14, 2) NOT NULL,
    audit_status     VARCHAR(10)    NOT NULL
);

CREATE TABLE fact_pos_fb (
    pos_batch_id   INTEGER        NOT NULL PRIMARY KEY,
    date_key       DATE           NOT NULL REFERENCES dim_date (date_key),
    hotel_id       VARCHAR(8)     NOT NULL REFERENCES dim_hotel (hotel_id),
    outlet_type    VARCHAR(20)    NOT NULL,
    covers         INTEGER        NOT NULL CHECK (covers >= 0),
    fb_revenue_chf DECIMAL(14, 2) NOT NULL,
    batch_closed   BOOLEAN        NOT NULL
);

CREATE TABLE fact_budget_daily (
    date_key            DATE           NOT NULL REFERENCES dim_date (date_key),
    hotel_id            VARCHAR(8)     NOT NULL REFERENCES dim_hotel (hotel_id),
    budget_rooms_sold   INTEGER        NOT NULL CHECK (budget_rooms_sold >= 0),
    budget_room_rev_chf DECIMAL(14, 2) NOT NULL,
    budget_fb_rev_chf   DECIMAL(14, 2) NOT NULL,
    PRIMARY KEY (date_key, hotel_id)
);

-- -----------------------------------------------------------------------------
-- vw_daily_property_kpis
-- One row per business date x hotel, built only from trusted records:
--   * room nights from audits with audit_status = 'POSTED'
--   * F&B revenue from POS batches with batch_closed = TRUE
--
--   available_rooms = total_rooms - ooo_rooms
--   occupancy_pct   = rooms_sold / available_rooms            (ratio, 0 to 1)
--   adr_chf         = paid room revenue / paid rooms sold     (paid segments only)
--   revpar_chf      = room revenue / available_rooms
--   trevpar_chf     = (room revenue + F&B revenue) / available_rooms
-- -----------------------------------------------------------------------------
CREATE OR REPLACE VIEW vw_daily_property_kpis AS
WITH rooms AS (
    SELECT
        f.date_key,
        f.hotel_id,
        SUM(f.rooms_sold)                                           AS rooms_sold,
        SUM(CASE WHEN COALESCE(s.is_paid_segment, FALSE)
                 THEN f.rooms_sold ELSE 0 END)                      AS paid_rooms_sold,
        MAX(f.ooo_rooms)                                            AS ooo_rooms,
        SUM(f.room_revenue_chf)                                     AS room_revenue_chf,
        SUM(CASE WHEN COALESCE(s.is_paid_segment, FALSE)
                 THEN f.room_revenue_chf ELSE 0 END)                AS paid_room_revenue_chf
    FROM fact_night_audit_rooms AS f
    LEFT JOIN dim_market_segment AS s
           ON s.segment_code = f.segment_code
    WHERE f.audit_status = 'POSTED'
    GROUP BY f.date_key, f.hotel_id
),
fb AS (
    SELECT
        p.date_key,
        p.hotel_id,
        SUM(p.covers)         AS fb_covers,
        SUM(p.fb_revenue_chf) AS fb_revenue_chf
    FROM fact_pos_fb AS p
    WHERE p.batch_closed
    GROUP BY p.date_key, p.hotel_id
)
SELECT
    r.date_key,
    r.hotel_id,
    h.hotel_name,
    h.operating_model,
    h.total_rooms,
    r.ooo_rooms,
    h.total_rooms - r.ooo_rooms                                     AS available_rooms,
    r.rooms_sold,
    r.paid_rooms_sold,
    CAST(r.room_revenue_chf AS DOUBLE)                              AS room_revenue_chf,
    CAST(r.paid_room_revenue_chf AS DOUBLE)                         AS paid_room_revenue_chf,
    COALESCE(fb.fb_covers, 0)                                       AS fb_covers,
    CAST(COALESCE(fb.fb_revenue_chf, 0) AS DOUBLE)                  AS fb_revenue_chf,
    ROUND(CAST(r.rooms_sold AS DOUBLE)
          / NULLIF(h.total_rooms - r.ooo_rooms, 0), 4)              AS occupancy_pct,
    ROUND(CAST(r.paid_room_revenue_chf AS DOUBLE)
          / NULLIF(r.paid_rooms_sold, 0), 2)                        AS adr_chf,
    ROUND(CAST(r.room_revenue_chf AS DOUBLE)
          / NULLIF(h.total_rooms - r.ooo_rooms, 0), 2)              AS revpar_chf,
    ROUND(CAST(r.room_revenue_chf + COALESCE(fb.fb_revenue_chf, 0) AS DOUBLE)
          / NULLIF(h.total_rooms - r.ooo_rooms, 0), 2)              AS trevpar_chf
FROM rooms AS r
INNER JOIN dim_hotel AS h
        ON h.hotel_id = r.hotel_id
LEFT JOIN fb
       ON fb.date_key = r.date_key
      AND fb.hotel_id = r.hotel_id;
