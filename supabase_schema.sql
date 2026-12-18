-- ============================================================================
-- SMSGate / Location dashboard — Supabase (PostgreSQL) schema
-- Paste this whole file into the Supabase SQL editor and run it once.
-- Re-running is safe: every object uses IF NOT EXISTS / idempotent guards.
-- ============================================================================

-- Needed for gen_random_uuid()
create extension if not exists pgcrypto;

-- ---------------------------------------------------------------------------
-- contacts: one row per mobile number the dashboard knows about.
-- consent must be recorded before a number can be messaged or located.
-- ---------------------------------------------------------------------------
create table if not exists public.contacts (
    id                  bigint generated always as identity primary key,
    name                text,
    phone               text not null unique,          -- E.164, e.g. +919876543210
    consent             boolean not null default false,
    consent_source      text,
    consent_recorded_at timestamptz,
    consent_revoked_at  timestamptz,
    operator            text,                           -- canonical carrier (Jio/Airtel/Vi/BSNL)
    operator_lookup_at  timestamptz,
    source              text not null default 'dashboard'  -- 'dashboard' | 'whatsapp'
        check (source in ('dashboard', 'whatsapp')),
    created_at          timestamptz not null default now()
);

create index if not exists idx_contacts_phone   on public.contacts (phone);
create index if not exists idx_contacts_consent on public.contacts (consent);

-- ---------------------------------------------------------------------------
-- whatsapp_inbound: raw numbers submitted over WhatsApp, with validation state.
-- A valid 10-digit Indian mobile becomes / links to a contact (consent still
-- defaults to false — locating is a separate, consent-gated step).
-- ---------------------------------------------------------------------------
create table if not exists public.whatsapp_inbound (
    id            bigint generated always as identity primary key,
    from_wa       text not null,                       -- WhatsApp sender id
    raw_text      text not null,                       -- message as received
    parsed_phone  text,                                -- normalised +91… if valid
    valid         boolean not null default false,
    reason        text,                                -- why invalid, if invalid
    contact_id    bigint references public.contacts (id) on delete set null,
    received_at   timestamptz not null default now()
);

create index if not exists idx_wa_inbound_received on public.whatsapp_inbound (received_at desc);

-- ---------------------------------------------------------------------------
-- operator_directory: carrier -> request format + service number (routing).
-- Mirrors operator_directory.csv so routing can live in the DB instead.
-- service_number stays NULL until an authorised operator fills it in.
-- ---------------------------------------------------------------------------
create table if not exists public.operator_directory (
    carrier        text primary key,
    aliases        text,                                -- pipe-separated brand names
    request_format text,                                -- e.g. 'CEL {num}'
    service_number text
);

-- ---------------------------------------------------------------------------
-- messages: every SMS in/out (plain sends, delivery reports, operator replies).
-- ---------------------------------------------------------------------------
create table if not exists public.messages (
    id                   bigint generated always as identity primary key,
    provider_message_id  text unique,
    direction            text not null check (direction in ('incoming', 'outgoing')),
    contact_id           bigint references public.contacts (id) on delete set null,
    phone                text not null,                 -- counterpart number / service number
    message              text not null,
    state                text not null,                 -- Pending / sent / delivered / failed / received
    occurred_at          timestamptz not null default now(),
    raw_json             jsonb
);

create index if not exists idx_messages_occurred on public.messages (occurred_at desc);
create index if not exists idx_messages_phone     on public.messages (phone);

-- ---------------------------------------------------------------------------
-- location_requests: audit trail of each consent-gated location request.
-- One row per request actually sent, with who authorised it.
-- ---------------------------------------------------------------------------
create table if not exists public.location_requests (
    id             bigint generated always as identity primary key,
    contact_id     bigint not null references public.contacts (id) on delete cascade,
    carrier        text not null,
    request_text   text not null,                       -- command sent, e.g. 'CEL 9198…'
    service_number text not null,                       -- where it was sent
    requested_by   text not null,                       -- dashboard user who confirmed
    consent_at     timestamptz,                         -- contact.consent_recorded_at at send time
    message_id     bigint references public.messages (id) on delete set null,
    created_at     timestamptz not null default now()
);

create index if not exists idx_location_requests_contact on public.location_requests (contact_id);

-- ---------------------------------------------------------------------------
-- Seed the operator directory (service_number left NULL on purpose — fill in
-- real values only for operators/services you are authorised to use).
-- ---------------------------------------------------------------------------
insert into public.operator_directory (carrier, aliases, request_format, service_number) values
    ('Jio',    'Reliance Jio|JIO|Jio Prepaid|Jio Postpaid',               '{num}',        null),
    ('Airtel', 'Bharti Airtel|Airtel Prepaid|Airtel Postpaid',           '{num}',        null),
    ('Vi',     'Vodafone|Idea|Vodafone Idea|Vodafone-Idea',              'CEL {num}',    null),
    ('BSNL',   'BSNL Prepaid|BSNL Postpaid|Bharat Sanchar Nigam',        'Getloc {num}', null),
    ('MTNL',   'MTNL Prepaid|MTNL Postpaid|Mahanagar Telephone Nigam',   null,           null)
on conflict (carrier) do nothing;

-- ---------------------------------------------------------------------------
-- Row Level Security: lock the tables so only the service_role key (used by
-- your backend) can read/write. The anon/public key gets nothing by default.
-- ---------------------------------------------------------------------------
alter table public.contacts          enable row level security;
alter table public.whatsapp_inbound  enable row level security;
alter table public.operator_directory enable row level security;
alter table public.messages          enable row level security;
alter table public.location_requests enable row level security;
-- No policies are created, so anon has no access. The service_role key bypasses
-- RLS and is what the backend should use (keep it server-side only, never ship
-- it to a browser). Add narrower policies later if you expose any table to anon.
