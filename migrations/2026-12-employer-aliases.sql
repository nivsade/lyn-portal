-- שמות ומספרים נוספים של מעסיק (אותו עסק בשם אחר או בח.פ אחר)
-- נשמרים באיחוד מעסיקים כפולים ובסנכרון טבלת הצוות, כדי שבפעם הבאה המעסיק יזוהה לבד.
create table if not exists public.lyn_employer_aliases (
  id uuid primary key default gen_random_uuid(),
  employer_id uuid not null references public.employers(id) on delete cascade,
  alias_number text unique,
  alias_name text,
  created_by uuid references public.profiles(id) on delete set null,
  created_at timestamptz not null default now()
);
create index if not exists lyn_employer_aliases_employer on public.lyn_employer_aliases (employer_id);
alter table public.lyn_employer_aliases enable row level security;
