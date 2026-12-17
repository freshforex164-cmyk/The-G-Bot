-- Autotrade module schema (PostgreSQL 13+). Idempotent: safe to run more than once.
-- The service connects with its own database role. These tables are NOT meant to be reachable from
-- a browser/PostgREST client: RLS is enabled with no policies and API roles lose all privileges.

create table if not exists autotrade_credentials (
  user_id         text        not null,                       -- your internal account id
  kind            text        not null check (kind in ('demo','real')),
  ciphertext      bytea       not null,                       -- AES-256-GCM blob: format | key version | nonce | ct+tag
  key_version     smallint    not null,                       -- which vault key encrypted it (rotation)
  status          text        not null default 'active' check (status in ('active','expired')),
  captured_at     timestamptz not null default now(),
  last_checked_at timestamptz,
  last_error      text,
  meta            jsonb       not null default '{}'::jsonb,   -- non-secret refresh metadata (capture method, derived flag)
  primary key (user_id, kind)
);
create index if not exists autotrade_credentials_recheck
  on autotrade_credentials (last_checked_at nulls first) where status = 'active';

create table if not exists autotrade_settings (
  user_id    text        primary key,
  settings   jsonb       not null,                            -- TradingSettings (validated in code)
  updated_at timestamptz not null default now()
);
-- Stake strategy keys inside settings (Phase 3): stake_mode 'fixed' | 'martingale' (default 'fixed'),
-- martingale_multiplier (default 2.0), martingale_max_steps (default 3), base_stake (null = use stake).
-- Older rows without these keys read as the defaults; the checks below only reject invalid values.
do $$
begin
  if not exists (select 1 from pg_constraint where conname = 'autotrade_settings_stake_mode') then
    alter table autotrade_settings add constraint autotrade_settings_stake_mode
      check (coalesce(settings->>'stake_mode', 'fixed') in ('fixed', 'martingale'));
  end if;
  if not exists (select 1 from pg_constraint where conname = 'autotrade_settings_martingale') then
    alter table autotrade_settings add constraint autotrade_settings_martingale
      check (coalesce((settings->>'martingale_multiplier')::numeric, 2.0) between 1.1 and 5
             and coalesce((settings->>'martingale_max_steps')::int, 3) between 1 and 6
             and (settings->>'base_stake' is null or (settings->>'base_stake')::numeric >= 1));
  end if;
end $$;

create table if not exists autotrade_trades (
  id              bigserial   primary key,
  user_id         text        not null,
  client_ref      text        not null,                       -- our idempotency key, written BEFORE the order is sent
  mode            text        not null check (mode in ('demo','live')),
  asset           text        not null,
  direction       text        not null check (direction in ('CALL','PUT')),
  stake           numeric(12,2) not null,
  expiry_seconds  integer     not null,
  status          text        not null default 'pending'
                  check (status in ('pending','open','settled','failed','unknown')),
  broker_trade_id text,
  payout          smallint,                                   -- payout % read from the feed at order time
  outcome         text        check (outcome in ('win','loss','draw')),
  profit          numeric(12,2),
  reason          text        not null default '',
  meta            jsonb       not null default '{}'::jsonb,
  error           text,
  opened_at       timestamptz not null default now(),
  settled_at      timestamptz,
  unique (user_id, client_ref)
);
create index if not exists autotrade_trades_user_opened on autotrade_trades (user_id, opened_at desc);
create index if not exists autotrade_trades_pnl on autotrade_trades (user_id, mode, settled_at) where status = 'settled';
create index if not exists autotrade_trades_open on autotrade_trades (user_id) where status in ('pending','open');

create table if not exists autotrade_bot_state (
  user_id         text        primary key,
  desired_running boolean     not null default false,         -- resume after a service restart
  status          text        not null,
  last_error      text,
  updated_at      timestamptz not null default now()
);

-- Last known account balance per account type, so it survives restarts (/at_balance).
create table if not exists autotrade_balances (
  user_id    text          not null,
  kind       text          not null check (kind in ('demo','real')),
  balance    numeric(14,2) not null,
  updated_at timestamptz   not null default now(),
  primary key (user_id, kind)
);

create table if not exists autotrade_audit (
  id         bigserial   primary key,
  user_id    text,
  event      text        not null,
  detail     jsonb       not null default '{}'::jsonb,        -- never contains tokens
  created_at timestamptz not null default now()
);
create index if not exists autotrade_audit_user on autotrade_audit (user_id, created_at desc);

create table if not exists autotrade_martingale_sequences (
  sequence_id              text          primary key,
  user_id                  text          not null,
  mode                     text          not null check (mode in ('demo','live')),
  asset                    text          not null,
  base_stake               numeric(12,2) not null,
  current_step             integer       not null default 0,
  current_stake            numeric(12,2) not null,
  status                   text          not null default 'IDLE'
                           check (status in (
                             'IDLE',
                             'INITIAL_TRADE_OPEN',
                             'RECOVERY_PENDING',
                             'RECOVERY_TRADE_OPEN',
                             'COMPLETED_SUCCESS',
                             'COMPLETED_LOSS',
                             'SETTLEMENT_UNKNOWN',
                             'PAUSED'
                           )),
  initial_client_ref       text,
  recovery_client_refs     jsonb         not null default '[]'::jsonb,
  initial_broker_trade_id  text,
  recovery_broker_trade_ids jsonb        not null default '[]'::jsonb,
  accumulated_pnl          numeric(12,2) not null default 0.00,
  last_confirmed_outcome   text          check (last_confirmed_outcome in ('win','loss','draw','unknown')),
  recovery_pending         boolean       not null default false,
  direction                text          not null check (direction in ('CALL','PUT')),
  meta                     jsonb         not null default '{}'::jsonb,
  created_at               timestamptz   not null default now(),
  updated_at               timestamptz   not null default now()
);
create index if not exists autotrade_martingale_seq_user on autotrade_martingale_sequences (user_id, status);
create index if not exists autotrade_martingale_seq_active on autotrade_martingale_sequences (user_id) where status in ('INITIAL_TRADE_OPEN','RECOVERY_PENDING','RECOVERY_TRADE_OPEN','SETTLEMENT_UNKNOWN','PAUSED');
alter table autotrade_martingale_sequences enable row level security;


-- Lock the tables down for API roles (no-ops where those roles do not exist).
alter table autotrade_credentials enable row level security;
alter table autotrade_settings    enable row level security;
alter table autotrade_trades      enable row level security;
alter table autotrade_bot_state   enable row level security;
alter table autotrade_audit       enable row level security;
alter table autotrade_balances    enable row level security;
do $$
declare r text;
begin
  foreach r in array array['anon','authenticated'] loop
    if exists (select 1 from pg_roles where rolname = r) then
      execute format('revoke all on autotrade_credentials, autotrade_settings, autotrade_trades, autotrade_bot_state, autotrade_audit, autotrade_balances, autotrade_martingale_sequences from %I', r);
    end if;
  end loop;
end $$;


-- G BOT Monetization & Token Entitlement tables (Stage 1)
create table if not exists token_balances (
  user_id                text        primary key,
  daily_free             integer     not null default 0 check (daily_free >= 0),
  purchased              integer     not null default 0 check (purchased >= 0),
  referral               integer     not null default 0 check (referral >= 0),
  last_daily_grant_date  date,
  created_at             timestamptz not null default now(),
  updated_at             timestamptz not null default now()
);

create table if not exists token_reservations (
  id                     bigserial   primary key,
  user_id                text        not null,
  sequence_id            text        not null unique,
  amount                 integer     not null check (amount > 0),
  daily_free_amount      integer     not null default 0 check (daily_free_amount >= 0),
  purchased_amount       integer     not null default 0 check (purchased_amount >= 0),
  referral_amount        integer     not null default 0 check (referral_amount >= 0),
  status                 text        not null default 'pending'
                         check (status in ('pending', 'finalized', 'released')),
  created_at             timestamptz not null default now(),
  updated_at             timestamptz not null default now(),
  finalized_at           timestamptz,
  released_at            timestamptz,
  meta                   jsonb       not null default '{}'::jsonb
);
create index if not exists token_reservations_user on token_reservations (user_id, created_at desc);
create index if not exists token_reservations_status on token_reservations (status);

create table if not exists token_ledger (
  id                     bigserial   primary key,
  user_id                text        not null,
  transaction_type       text        not null
                         check (transaction_type in (
                           'daily_grant',
                           'daily_expiry',
                           'reservation_created',
                           'reservation_finalized',
                           'reservation_released',
                           'purchase_credit',
                           'referral_credit',
                           'refund',
                           'reversal',
                           'admin_adjustment'
                         )),
  amount                 integer     not null,
  token_source           text        not null
                         check (token_source in ('daily_free', 'purchased', 'referral', 'mixed')),
  daily_free_delta       integer     not null default 0,
  purchased_delta        integer     not null default 0,
  referral_delta         integer     not null default 0,
  sequence_id            text,
  idempotency_key        text        not null unique,
  created_at             timestamptz not null default now(),
  meta                   jsonb       not null default '{}'::jsonb
);
create index if not exists token_ledger_user on token_ledger (user_id, created_at desc);
create index if not exists token_ledger_seq on token_ledger (sequence_id) where sequence_id is not null;

alter table token_balances     enable row level security;
alter table token_reservations enable row level security;
alter table token_ledger       enable row level security;
do $$
declare r text;
begin
  foreach r in array array['anon','authenticated'] loop
    if exists (select 1 from pg_roles where rolname = r) then
      execute format('revoke all on token_balances, token_reservations, token_ledger from %I', r);
    end if;
  end loop;
end $$;


-- G BOT Payments & Webhook tables
create table if not exists payment_transactions (
  id                     bigserial   primary key,
  reference              text        not null unique,
  provider               text        not null default 'paystack',
  user_id                text        not null,
  package_id             text        not null,
  amount                 numeric(12,2) not null,
  currency               text        not null default 'NGN',
  status                 text        not null default 'pending'
                         check (status in ('pending', 'processing', 'successful', 'failed', 'cancelled', 'expired', 'refunded', 'disputed')),
  token_amount           integer     not null default 0,
  token_fulfilled        boolean     not null default false,
  checkout_url           text,
  created_at             timestamptz not null default now(),
  verified_at            timestamptz,
  fulfilled_at           timestamptz,
  meta                   jsonb       not null default '{}'::jsonb
);
create index if not exists payment_transactions_user on payment_transactions (user_id, created_at desc);
create index if not exists payment_transactions_status on payment_transactions (status);

create table if not exists payment_webhook_events (
  id                     bigserial   primary key,
  event_id               text        not null unique,
  provider               text        not null default 'paystack',
  event_type             text        not null,
  reference              text        not null,
  raw_payload            jsonb       not null default '{}'::jsonb,
  processed              boolean     not null default false,
  created_at             timestamptz not null default now()
);
create index if not exists payment_webhook_events_ref on payment_webhook_events (reference);

-- G BOT Referral tables
create table if not exists referral_codes (
  user_id                text        primary key,
  code                   text        not null unique,
  created_at             timestamptz not null default now()
);

create table if not exists referral_attributions (
  id                          bigserial   primary key,
  referrer_user_id            text        not null,
  referred_user_id            text        not null unique,
  referral_code               text        not null,
  status                      text        not null default 'pending'
                              check (status in ('pending', 'qualified', 'rewarded', 'rejected')),
  qualifying_transaction_ref  text,
  reward_amount               integer     not null default 0,
  created_at                  timestamptz not null default now(),
  qualified_at                timestamptz,
  rewarded_at                 timestamptz,
  meta                        jsonb       not null default '{}'::jsonb
);
create index if not exists referral_attributions_referrer on referral_attributions (referrer_user_id);

-- G BOT Entitlements table
create table if not exists user_entitlements (
  id                     bigserial   primary key,
  user_id                text        not null,
  feature                text        not null,
  status                 text        not null default 'active'
                         check (status in ('active', 'expired', 'revoked', 'suspended')),
  expires_at             timestamptz,
  package_id             text,
  created_at             timestamptz not null default now(),
  updated_at             timestamptz not null default now(),
  unique (user_id, feature)
);

alter table payment_transactions   enable row level security;
alter table payment_webhook_events enable row level security;
alter table referral_codes         enable row level security;
alter table referral_attributions  enable row level security;
alter table user_entitlements      enable row level security;

do $$
declare r text;
begin
  foreach r in array array['anon','authenticated'] loop
    if exists (select 1 from pg_roles where rolname = r) then
      execute format('revoke all on payment_transactions, payment_webhook_events, referral_codes, referral_attributions, user_entitlements from %I', r);
    end if;
  end loop;
end $$;
