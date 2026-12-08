-- Migration 005: Local PostgreSQL table for /api/crud INSERT test endpoint (converted from Supabase).
create table if not exists public.crud_test (
  id bigserial primary key,
  content text not null check (char_length(content) between 1 and 1000),
  created_at timestamptz not null default now()
);

alter table public.crud_test enable row level security;
revoke all on public.crud_test from public, anon, authenticated;
grant select, insert on public.crud_test to service_role;
grant usage, select on sequence public.crud_test_id_seq to service_role;
