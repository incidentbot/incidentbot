-- Run by `make db-bootstrap-local`. Doing it again changes nothing.
SELECT 'CREATE ROLE incident_bot_dev LOGIN PASSWORD ''postgres'''
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'incident_bot_dev') \gexec

SELECT 'CREATE DATABASE incident_bot_dev OWNER incident_bot_dev'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'incident_bot_dev') \gexec
