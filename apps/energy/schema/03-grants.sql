-- Read-only access for Grafana to everything, now and in the future. CNPG
-- revokes CONNECT from PUBLIC, so the role needs it explicitly.
GRANT CONNECT ON DATABASE energy TO grafana;
GRANT USAGE ON SCHEMA public TO grafana;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO grafana;
ALTER DEFAULT PRIVILEGES FOR ROLE ltss IN SCHEMA public GRANT SELECT ON TABLES TO grafana;
