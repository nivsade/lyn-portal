-- Past debts per employer and insurance company. Run once in Supabase > SQL Editor (safe to run again).
create table if not exists public.lyn_debts (
  id uuid primary key default gen_random_uuid(),
  employer_id uuid not null references public.employers(id) on delete cascade,
  insurance_company text not null,
  amount numeric(14,2),
  status text,
  updated_on date,
  sent_on date,
  notes text,
  changed_by uuid references public.profiles(id) on delete set null,
  changed_at timestamptz not null default now(),
  unique (employer_id, insurance_company)
);
alter table public.lyn_debts enable row level security;
