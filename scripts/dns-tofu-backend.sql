\set ON_ERROR_STOP on

-- Run once as the PostgreSQL administrator on jaguar. Set SCRAM passwords for
-- the two login roles through the client password prompt after this bootstrap.
SELECT 'CREATE ROLE rbx_tofu_dns_local LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'rbx_tofu_dns_local') \gexec
SELECT 'CREATE ROLE rbx_tofu_dns_thinkcentre LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'rbx_tofu_dns_thinkcentre') \gexec
SELECT 'CREATE DATABASE rbx_tofu_dns'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'rbx_tofu_dns') \gexec
REVOKE ALL ON DATABASE rbx_tofu_dns FROM PUBLIC;
GRANT CONNECT ON DATABASE rbx_tofu_dns TO rbx_tofu_dns_local, rbx_tofu_dns_thinkcentre;

\connect rbx_tofu_dns
BEGIN;
CREATE SCHEMA IF NOT EXISTS rbx_dns;
CREATE SEQUENCE IF NOT EXISTS public.global_states_id_seq AS bigint;
CREATE TABLE IF NOT EXISTS rbx_dns.states (
    id bigint NOT NULL DEFAULT nextval('public.global_states_id_seq') PRIMARY KEY,
    name text UNIQUE CHECK (name = 'default'),
    data text
);
GRANT USAGE ON SCHEMA rbx_dns TO rbx_tofu_dns_local, rbx_tofu_dns_thinkcentre;
GRANT USAGE ON SEQUENCE public.global_states_id_seq TO rbx_tofu_dns_local, rbx_tofu_dns_thinkcentre;
GRANT SELECT, INSERT, UPDATE ON rbx_dns.states TO rbx_tofu_dns_local, rbx_tofu_dns_thinkcentre;
COMMIT;
