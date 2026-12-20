-- File fixing inside the portal. Run once in Supabase > SQL Editor (safe to run again).
-- Allows several files per employer and month (original, fixed, re-transmission)
-- instead of one file that replaces the previous one.
alter table public.uploads drop constraint if exists uploads_employer_id_report_month_key;
alter table public.uploads add column if not exists file_kind text not null default 'העלאה';
alter table public.uploads add column if not exists content_hash text;
alter table public.uploads add column if not exists salary_months text;
create index if not exists idx_uploads_employer_hash on public.uploads(employer_id, content_hash);
