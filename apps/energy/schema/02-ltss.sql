-- Depends on the table ltss, which LTSS creates (as a hypertable) when Home
-- Assistant first connects; run.sh applies this file only once it exists.
-- Idempotent.

ALTER TABLE ltss SET (timescaledb.compress,
  timescaledb.compress_segmentby = 'entity_id', timescaledb.compress_orderby = 'time DESC');
SELECT add_compression_policy('ltss', INTERVAL '30 days', if_not_exists => TRUE);

-- 15-minute buckets per entity, numeric states only ('unavailable' and
-- friends are skipped). Real-time: the part newer than the last refresh is
-- aggregated on the fly.
CREATE MATERIALIZED VIEW IF NOT EXISTS ltss_15m
WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
SELECT
  time_bucket(INTERVAL '15 minutes', time) AS bucket,
  entity_id,
  first(state::double precision, time)     AS v_first,
  last(state::double precision, time)      AS v_last,
  avg(state::double precision)             AS v_avg,
  min(state::double precision)             AS v_min,
  max(state::double precision)             AS v_max,
  count(*)                                 AS samples
FROM ltss
WHERE state ~ '^-?[0-9]+([.][0-9]+)?([eE][-+]?[0-9]+)?$'
GROUP BY 1, 2
WITH NO DATA;

SELECT add_continuous_aggregate_policy('ltss_15m',
  start_offset => INTERVAL '3 days',
  end_offset => INTERVAL '15 minutes',
  schedule_interval => INTERVAL '15 minutes',
  if_not_exists => TRUE);

-- One series per meter for Grafana: LTSS counter deltas per 15 minutes from the
-- first live bucket on, the SolarEdge cloud data before it. Both label an
-- interval with its start. A bucket without a sample attributes its energy to
-- the next bucket that has one; counter resets (negative delta) count as 0.
-- Meters that exist only at SolarEdge (consumption, self_consumption) end at
-- the cutover; derive them from the live meters in the query instead.
CREATE OR REPLACE VIEW energy_15m AS
WITH live AS (
  SELECT
    c.bucket AS time,
    m.meter,
    greatest(c.v_last - lag(c.v_last) OVER (PARTITION BY c.entity_id ORDER BY c.bucket), 0) * m.to_wh AS wh
  FROM ltss_15m c
  JOIN entity_meter m USING (entity_id)
)
SELECT time, meter, wh FROM live WHERE wh IS NOT NULL
UNION ALL
SELECT s.time, s.meter, s.wh
FROM solaredge_energy s
WHERE s.time < (SELECT min(time) FROM live WHERE wh IS NOT NULL);

-- Daily kWh per meter for Grafana's day/month charts, continuous over every
-- source: energy_15m (V1, V2 15 min and live) summed per local day, plus the
-- days that exist only in solaredge_energy_daily (the V2 DAY gap before the
-- 15-minute window). A day/meter that has 15-minute rows wins.
CREATE OR REPLACE VIEW energy_daily AS
WITH q AS (
  SELECT (time AT TIME ZONE 'Europe/Berlin')::date AS day, meter, sum(wh) / 1000 AS kwh
  FROM energy_15m
  GROUP BY 1, 2
)
SELECT day, meter, kwh FROM q
UNION ALL
SELECT d.day, d.meter, d.wh / 1000
FROM solaredge_energy_daily d
WHERE NOT EXISTS (SELECT 1 FROM q WHERE q.day = d.day AND q.meter = d.meter);
