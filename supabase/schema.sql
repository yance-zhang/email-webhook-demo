-- InvoiceFlow email, attachment, and OCR persistence schema.
-- Apply once in the Supabase SQL Editor before starting the webhook.

create table if not exists public.emails (
    id uuid primary key default gen_random_uuid(),
    provider_message_id text unique,
    sender_email text not null default '',
    subject text,
    text_body text not null default '',
    html_body text not null default '',
    received_at timestamptz not null default now(),
    processing_status text not null default 'received'
        check (processing_status in ('received', 'processing', 'completed', 'failed')),
    error_message text,
    created_at timestamptz not null default now()
);

-- One row per unique file hash. A file can be linked to multiple emails.
create table if not exists public.attachments (
    id uuid primary key default gen_random_uuid(),
    email_id uuid not null references public.emails(id) on delete cascade,
    file_hash text not null unique check (file_hash ~ '^[a-f0-9]{64}$'),
    file_name text not null,
    mime_type text,
    file_size bigint not null check (file_size >= 0),
    storage_bucket text not null default 'invoice-files',
    storage_path text not null unique,
    processing_status text not null default 'uploaded'
        check (processing_status in ('uploaded', 'ocr_pending', 'ocr_completed', 'failed', 'unsupported')),
    created_at timestamptz not null default now()
);

create table if not exists public.email_attachments (
    email_id uuid not null references public.emails(id) on delete cascade,
    attachment_id uuid not null references public.attachments(id) on delete cascade,
    source_field text,
    created_at timestamptz not null default now(),
    primary key (email_id, attachment_id)
);

create table if not exists public.ocr_results (
    id uuid primary key default gen_random_uuid(),
    attachment_id uuid not null references public.attachments(id) on delete cascade,
    attempt_number integer not null check (attempt_number > 0),
    status text not null check (status in ('completed', 'failed', 'needs_review', 'skipped')),
    engine text,
    raw_text text not null default '',
    extracted_fields jsonb not null default '{}'::jsonb,
    confidence_score numeric(5, 4) check (confidence_score is null or confidence_score between 0 and 1),
    error_message text,
    processed_at timestamptz not null default now(),
    created_at timestamptz not null default now(),
    unique (attachment_id, attempt_number)
);

create index if not exists idx_emails_received_at on public.emails (received_at desc);
create index if not exists idx_emails_processing_status on public.emails (processing_status);
create index if not exists idx_email_attachments_attachment_id on public.email_attachments (attachment_id);
create index if not exists idx_attachments_processing_status on public.attachments (processing_status);
create index if not exists idx_ocr_results_attachment_id on public.ocr_results (attachment_id, attempt_number desc);

alter table public.emails enable row level security;
alter table public.attachments enable row level security;
alter table public.email_attachments enable row level security;
alter table public.ocr_results enable row level security;

grant all on public.emails to service_role;
grant all on public.attachments to service_role;
grant all on public.email_attachments to service_role;
grant all on public.ocr_results to service_role;

-- Private bucket. The Python backend accesses it with the server-side Supabase key.
insert into storage.buckets (id, name, public)
values ('invoice-files', 'invoice-files', false)
on conflict (id) do update set public = false;
