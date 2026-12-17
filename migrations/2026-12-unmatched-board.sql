-- Unmatched-contributions board. Run once in Supabase > SQL Editor.
-- Safe to run again: every statement checks before it changes anything.

-- Who handles which error types (e.g. missing documents / disability -> the errors handler).
create table if not exists public.lyn_unmatched_rules (
  id uuid primary key default gen_random_uuid(),
  keyword text not null unique,
  assignee_id uuid not null references public.profiles(id) on delete cascade,
  created_at timestamptz not null default now()
);
alter table public.lyn_unmatched_rules enable row level security;

-- Extra handling fields on each case.
alter table public.lyn_feedback_cases add column if not exists assignee_id uuid references public.profiles(id) on delete set null;
alter table public.lyn_feedback_cases add column if not exists contact_email text;
alter table public.lyn_feedback_cases add column if not exists updated_by uuid references public.profiles(id) on delete set null;
alter table public.lyn_feedback_cases add column if not exists updated_at timestamptz default now();
create unique index if not exists lyn_feedback_cases_employer_case_key on public.lyn_feedback_cases(employer_id, case_key);

-- Insurance agent shown next to each case.
alter table public.lyn_employer_details add column if not exists insurance_agent text;
