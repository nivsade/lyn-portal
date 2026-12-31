-- Loss of work capacity (א.כ.ע) corrections made while fixing files.
-- Each row is one employee / month / fund whose AKA rate was corrected (or could not be,
-- because the money was already transferred). Referents of the employer see new rows as alerts.
-- Run once in Supabase > SQL Editor (safe to run again).
create table if not exists public.lyn_aka_alerts (
  id uuid primary key default gen_random_uuid(),
  employer_id uuid not null references public.employers(id) on delete cascade,
  salary_month date,
  employee_id text,
  employee_name text,
  fund_name text,
  fund_code text,
  old_rate text,
  new_rate text,
  old_amount numeric(14,2),
  new_amount numeric(14,2),
  status text not null,
  source text,
  reason text,
  file_name text,
  created_by uuid references public.profiles(id) on delete set null,
  created_at timestamptz not null default now(),
  seen_by uuid references public.profiles(id) on delete set null,
  seen_at timestamptz,
  unique (employer_id, salary_month, employee_id, fund_code, new_rate)
);
create index if not exists idx_aka_alerts_open on public.lyn_aka_alerts(employer_id) where seen_at is null;
alter table public.lyn_aka_alerts enable row level security;
