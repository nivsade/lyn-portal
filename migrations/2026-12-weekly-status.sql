-- Weekly status ("סטטוס שבועי"). Run once in Supabase > SQL Editor.
-- Safe to run again: every statement checks before it changes anything.

-- One meeting summary per referent per week (week starts on Sunday).
create table if not exists public.lyn_weekly_summaries (
  id uuid primary key default gen_random_uuid(),
  referent_id uuid not null references public.profiles(id) on delete cascade,
  week_start date not null,
  progress text,
  blockers text,
  decisions text,
  metrics jsonb,                -- the numbers as shown when the summary was saved
  saved_by uuid references public.profiles(id) on delete set null,
  saved_at timestamptz not null default now(),
  created_at timestamptz not null default now(),
  unique (referent_id, week_start),
  check (extract(isodow from week_start) = 7)
);

-- Tasks. One row per task: an unfinished task shows again every week until it is done.
create table if not exists public.lyn_weekly_tasks (
  id uuid primary key default gen_random_uuid(),
  referent_id uuid not null references public.profiles(id) on delete cascade,
  week_start date not null,     -- the week it was opened in
  description text not null check (length(description) between 1 and 200),
  owner_id uuid references public.profiles(id) on delete set null,
  due_date date,
  status text not null default 'פתוחה' check (status in ('פתוחה','בטיפול','הושלמה')),
  employer_id uuid references public.employers(id) on delete set null,
  case_key text,
  completed_at timestamptz,
  created_by uuid references public.profiles(id) on delete set null,
  updated_by uuid references public.profiles(id) on delete set null,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create index if not exists idx_lyn_weekly_tasks_referent on public.lyn_weekly_tasks(referent_id, week_start);

-- Only the portal server (service-role key) reads and writes these tables.
alter table public.lyn_weekly_summaries enable row level security;
alter table public.lyn_weekly_tasks enable row level security;
