-- Read-only access for Grafana to everything, now and in the future.
GRANT USAGE ON SCHEMA public TO grafana;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO grafana;
ALTER DEFAULT PRIVILEGES FOR ROLE ltss IN SCHEMA public GRANT SELECT ON TABLES TO grafana;
