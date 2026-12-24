-- Hisaab shared database. Run this once in Supabase: SQL Editor -> New query -> paste -> Run.

create table if not exists companies (
  code text primary key,
  name text not null,
  pw_salt text not null,
  pw_hash text not null,
  trip_seq int not null default 0,
  dev_seq int not null default 0,
  created_at timestamptz not null default now()
);

create table if not exists records (
  company text not null references companies(code) on delete cascade,
  kind text not null,          -- veh, drv, trip, ev, mnt, exp, cfg
  id bigint not null,
  data jsonb not null,
  deleted boolean not null default false,
  updated_at timestamptz not null default now(),
  primary key (company, kind, id)
);
create index if not exists records_company_updated on records (company, updated_at);

-- Only the Render server (secret key) may touch the data. No public access.
alter table companies enable row level security;
alter table records enable row level security;

create or replace function next_counter(c text, which text) returns int
language plpgsql as $$
declare n int;
begin
  if which = 'trip' then
    update companies set trip_seq = trip_seq + 1 where code = c returning trip_seq into n;
  else
    update companies set dev_seq = dev_seq + 1 where code = c returning dev_seq into n;
  end if;
  return n;
end $$;
revoke all on function next_counter(text, text) from public, anon, authenticated;

-- Private bucket for photos (odometer, fuel slips, bills).
insert into storage.buckets (id, name, public) values ('photos', 'photos', false)
on conflict (id) do nothing;
