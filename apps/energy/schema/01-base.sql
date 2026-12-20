-- Everything that does not depend on LTSS's own table. Idempotent; run by the
-- CronJob energy-schema as the database owner (role ltss).

-- SolarEdge cloud history (mise run energy:solaredge-import). Times are UTC
-- instants (timestamptz) of the start of the interval. source is the API the
-- row came from: v1 (monitoring API V1, offline copies up to 2025) or v2.
CREATE TABLE IF NOT EXISTS solaredge_energy (
  time  timestamptz      NOT NULL,
  meter text             NOT NULL, -- production, consumption, self_consumption, feed_in, purchased
  wh    double precision NOT NULL, -- energy in the 15 minutes starting at time
  source text            NOT NULL DEFAULT 'v1',
  PRIMARY KEY (time, meter)
);
SELECT create_hypertable('solaredge_energy', 'time',
  chunk_time_interval => INTERVAL '365 days', if_not_exists => TRUE);

CREATE TABLE IF NOT EXISTS solaredge_power (
  time  timestamptz      NOT NULL,
  meter text             NOT NULL,
  w     double precision NOT NULL, -- average power over the 15 minutes starting at time
  source text            NOT NULL DEFAULT 'v2',
  PRIMARY KEY (time, meter)
);
SELECT create_hypertable('solaredge_power', 'time',
  chunk_time_interval => INTERVAL '365 days', if_not_exists => TRUE);

CREATE TABLE IF NOT EXISTS solaredge_storage (
  time             timestamptz NOT NULL,
  battery          text        NOT NULL, -- serial number
  power_w          double precision,      -- positive: charging, negative: discharging (V1 power as is; V2 chargePower - dischargePower)
  soc_pct          double precision,      -- percent 0..100
  charged_wh_total double precision,
  discharged_wh_total double precision,
  charge_wh        double precision,      -- V2 only: energy charged/discharged in the 15 minutes starting at time
  discharge_wh     double precision,
  remaining_wh     double precision,      -- V2 only: energy stored in the battery at time
  source           text        NOT NULL DEFAULT 'v1',
  PRIMARY KEY (time, battery)
);
SELECT create_hypertable('solaredge_storage', 'time',
  chunk_time_interval => INTERVAL '365 days', if_not_exists => TRUE);

-- Per local day (Europe/Berlin), for the part of the history that is too old for
-- 15-minute data (V2 serves QUARTER_HOUR only for the last year): the days between
-- the V1 export and the V2 15-minute window. Same meters as solaredge_energy; the
-- view energy_daily (02-ltss.sql) merges it with the 15-minute series.
CREATE TABLE IF NOT EXISTS solaredge_energy_daily (
  day    date             NOT NULL,
  meter  text             NOT NULL, -- production, consumption, self_consumption, feed_in, purchased
  wh     double precision NOT NULL,
  source text             NOT NULL DEFAULT 'v2',
  PRIMARY KEY (day, meter)
);
SELECT create_hypertable('solaredge_energy_daily', 'day',
  chunk_time_interval => INTERVAL '365 days', if_not_exists => TRUE);

-- Tables that already existed without the column (create-if-not-exists skips them).
ALTER TABLE solaredge_energy  ADD COLUMN IF NOT EXISTS source text NOT NULL DEFAULT 'v1';
ALTER TABLE solaredge_power   ADD COLUMN IF NOT EXISTS source text NOT NULL DEFAULT 'v2';
ALTER TABLE solaredge_storage ADD COLUMN IF NOT EXISTS source text NOT NULL DEFAULT 'v1';
ALTER TABLE solaredge_storage ADD COLUMN IF NOT EXISTS charge_wh    double precision;
ALTER TABLE solaredge_storage ADD COLUMN IF NOT EXISTS discharge_wh double precision;
ALTER TABLE solaredge_storage ADD COLUMN IF NOT EXISTS remaining_wh double precision;

-- Compression (columnstore): old chunks only, a re-run of the import may
-- still insert into compressed chunks (TimescaleDB supports it).
ALTER TABLE solaredge_energy SET (timescaledb.compress,
  timescaledb.compress_segmentby = 'meter', timescaledb.compress_orderby = 'time DESC');
SELECT add_compression_policy('solaredge_energy', INTERVAL '180 days', if_not_exists => TRUE);
ALTER TABLE solaredge_power SET (timescaledb.compress,
  timescaledb.compress_segmentby = 'meter', timescaledb.compress_orderby = 'time DESC');
SELECT add_compression_policy('solaredge_power', INTERVAL '180 days', if_not_exists => TRUE);
ALTER TABLE solaredge_storage SET (timescaledb.compress,
  timescaledb.compress_segmentby = 'battery', timescaledb.compress_orderby = 'time DESC');
SELECT add_compression_policy('solaredge_storage', INTERVAL '180 days', if_not_exists => TRUE);

-- Maps HA cumulative energy counters to the SolarEdge meter names, so the view
-- energy_15m can continue the SolarEdge series. to_wh converts the counter's
-- unit (all kWh today). The table is the source of truth here: rows are
-- upserted on every run, add new counters in this file.
CREATE TABLE IF NOT EXISTS entity_meter (
  entity_id text             PRIMARY KEY,
  meter     text             NOT NULL,
  to_wh     double precision NOT NULL DEFAULT 1000
);
INSERT INTO entity_meter (entity_id, meter, to_wh) VALUES
  ('sensor.pv_energy',                          'production',        1000),
  ('sensor.solaredge_i1_m1_ac_energy_exported', 'feed_in',           1000),
  ('sensor.solaredge_i1_m1_ac_energy_imported', 'purchased',         1000),
  ('sensor.battery_charge_energy',              'battery_charge',    1000),
  ('sensor.battery_discharge_energy',           'battery_discharge', 1000),
  ('sensor.heat_energy',                        'heat',              1000),
  ('sensor.pumpe_energy_total',                 'pump',              1000),
  ('sensor.evcc_wallbox_charge_total_import',   'wallbox',           1000)
ON CONFLICT (entity_id) DO UPDATE SET meter = EXCLUDED.meter, to_wh = EXCLUDED.to_wh;
