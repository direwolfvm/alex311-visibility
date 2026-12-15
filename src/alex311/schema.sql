-- Alex311 visibility portal — Cloud SQL (Postgres) schema.
-- Idempotent: safe to re-run.

CREATE TABLE IF NOT EXISTS service_requests (
    service_request_id  TEXT PRIMARY KEY,          -- case number, e.g. 26-00013327
    sf_id               TEXT,
    status              TEXT,
    service_name        TEXT,
    service_code        TEXT,
    lat                 DOUBLE PRECISION,
    long                DOUBLE PRECISION,
    address             TEXT,
    zipcode             TEXT,
    requested_datetime      TIMESTAMPTZ,
    expected_datetime       TIMESTAMPTZ,
    updated_datetime        TIMESTAMPTZ,
    last_updated_datetime   TIMESTAMPTZ,
    closed_datetime         TIMESTAMPTZ,
    canceled_datetime       TIMESTAMPTZ,
    -- detail-only fields
    description         TEXT,
    origin              TEXT,
    source              TEXT,
    priority            TEXT,
    primary_service_department TEXT,
    agency_responsible  TEXT,
    status_notes        TEXT,
    closure_details     TEXT,
    parent_service_request_id TEXT,
    duplicate_parent_service_request_id TEXT,
    owner               TEXT,
    -- bookkeeping
    media_count         INTEGER NOT NULL DEFAULT 0,
    raw_list            JSONB,
    raw_detail          JSONB,
    first_seen_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_ingested_at    TIMESTAMPTZ,
    enriched_at         TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS sr_requested_idx ON service_requests (requested_datetime);
CREATE INDEX IF NOT EXISTS sr_service_name_idx ON service_requests (service_name);
CREATE INDEX IF NOT EXISTS sr_status_idx ON service_requests (status);
CREATE INDEX IF NOT EXISTS sr_needs_enrich_idx ON service_requests (enriched_at, last_updated_datetime);

CREATE TABLE IF NOT EXISTS media (
    media_id            TEXT PRIMARY KEY,           -- salesforce content id
    service_request_id  TEXT NOT NULL REFERENCES service_requests (service_request_id) ON DELETE CASCADE,
    file_name           TEXT,
    mime_type           TEXT,
    private             BOOLEAN NOT NULL DEFAULT FALSE,
    source_url          TEXT,
    created_datetime    TIMESTAMPTZ,
    stored_path         TEXT,          -- GCS object name or local relative path
    stored_bytes        BIGINT,
    stored_mime         TEXT,          -- actual stored content type (HEIC gets converted to JPEG)
    downloaded_at       TIMESTAMPTZ,
    download_error      TEXT
);

-- for databases created before stored_mime existed
ALTER TABLE media ADD COLUMN IF NOT EXISTS stored_mime TEXT;

CREATE INDEX IF NOT EXISTS media_sr_idx ON media (service_request_id);
CREATE INDEX IF NOT EXISTS media_pending_idx ON media (downloaded_at) WHERE downloaded_at IS NULL;

CREATE TABLE IF NOT EXISTS ingest_runs (
    run_id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind            TEXT NOT NULL,                 -- incremental | backfill | health
    started_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at     TIMESTAMPTZ,
    ok              BOOLEAN,
    range_start     TIMESTAMPTZ,
    range_end       TIMESTAMPTZ,
    records_seen    INTEGER,
    records_upserted INTEGER,
    details_fetched INTEGER,
    media_downloaded INTEGER,
    -- windows the portal refused to serve (volume rationing); the next run's
    -- lookback re-covers them, so a nonzero value is informational, not failure
    windows_incomplete INTEGER NOT NULL DEFAULT 0,
    error           TEXT
);

-- for databases created before windows_incomplete existed
ALTER TABLE ingest_runs ADD COLUMN IF NOT EXISTS windows_incomplete INTEGER NOT NULL DEFAULT 0;

CREATE INDEX IF NOT EXISTS ingest_runs_started_idx ON ingest_runs (started_at DESC);

-- ---------------------------------------------------------------------------
-- Gated submission layer (Option C). Nothing here reaches the City: these
-- tables record what our own layer was asked to do and what it decided, so
-- rate limits have a history to count and every decision is auditable. We are
-- the sender of record for anything we relay, so "who asked, when, and what we
-- did about it" has to be answerable.
-- ---------------------------------------------------------------------------

-- The resident-identity tables (submitters, submitter_sessions,
-- submitter_verifications) that once lived here were retired with the account
-- system: Firebase Authentication proves control of a mailbox now, and holds
-- the address instead of us. `submission_attempts.submitter_id` is the portal
-- account's user_id.
DROP TABLE IF EXISTS submitter_verifications;
DROP TABLE IF EXISTS submitter_sessions;
ALTER TABLE IF EXISTS submission_attempts DROP CONSTRAINT IF EXISTS submission_attempts_submitter_id_fkey;
DROP TABLE IF EXISTS submitters;

CREATE TABLE IF NOT EXISTS submission_attempts (
    attempt_id      BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    submitter_id    TEXT,                          -- the portal account (user_id)
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    service_code    TEXT NOT NULL,
    service_name    TEXT,
    address         TEXT,
    address_key     TEXT,                          -- normalized; what caps count on
    lat             DOUBLE PRECISION,
    long            DOUBLE PRECISION,
    description     TEXT,
    answers         JSONB,
    -- what the policy said, and why
    outcome         TEXT NOT NULL,                 -- allow | notice | review | block
    findings        JSONB NOT NULL DEFAULT '[]'::jsonb,
    cooldown_until  TIMESTAMPTZ,
    -- the relay itself, still gated and unused
    relayed_at      TIMESTAMPTZ,
    city_case_number TEXT
);

CREATE INDEX IF NOT EXISTS sa_submitter_idx ON submission_attempts (submitter_id, created_at DESC);
CREATE INDEX IF NOT EXISTS sa_address_idx ON submission_attempts (address_key, created_at DESC);
CREATE INDEX IF NOT EXISTS sa_pending_idx ON submission_attempts (created_at DESC)
    WHERE outcome = 'review' AND relayed_at IS NULL;

-- Every human decision on a held submission. Append-only by convention: a
-- reversal is a new row, so the trail of who decided what survives.
CREATE TABLE IF NOT EXISTS moderation_actions (
    action_id       BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    attempt_id      BIGINT NOT NULL REFERENCES submission_attempts (attempt_id) ON DELETE CASCADE,
    acted_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    actor           TEXT NOT NULL,                 -- who decided
    action          TEXT NOT NULL,                 -- approve | reject | block_submitter | note
    reason          TEXT
);

CREATE INDEX IF NOT EXISTS ma_attempt_idx ON moderation_actions (attempt_id, acted_at);


-- The submission queue. A browser cannot live in the public web image, and
-- Cloud Run rejects per-execution argument overrides in this project, so the
-- job cannot be told what to file on the command line. It takes its work from
-- here instead: the gated form queues a prepared request, a human approves it,
-- and the job drains approved rows one at a time.
ALTER TABLE submission_attempts ADD COLUMN IF NOT EXISTS submit_state TEXT NOT NULL DEFAULT 'prepared';
--   prepared  evaluated by the policy, nothing more
--   queued    a resident asked for it to be filed
--   approved  a human said yes; this is the per-request half of the live gate
--   filing    a worker has claimed it
--   filed     the City accepted it; city_case_number holds their number
--   failed    the worker could not file it; submit_error says why
--   cancelled withdrawn before filing
ALTER TABLE submission_attempts ADD COLUMN IF NOT EXISTS queued_at    TIMESTAMPTZ;
ALTER TABLE submission_attempts ADD COLUMN IF NOT EXISTS approved_at  TIMESTAMPTZ;
ALTER TABLE submission_attempts ADD COLUMN IF NOT EXISTS approved_by  TEXT;
ALTER TABLE submission_attempts ADD COLUMN IF NOT EXISTS submit_error TEXT;
ALTER TABLE submission_attempts ADD COLUMN IF NOT EXISTS tries        INTEGER NOT NULL DEFAULT 0;
-- Contact details travel with the request because some services refuse it
-- without them. They are the resident's own, given for this purpose, and go
-- to the City exactly as typed.
ALTER TABLE submission_attempts ADD COLUMN IF NOT EXISTS contact      JSONB;
-- The City's own spelling of the address, when we could find one. `address` is
-- what the resident typed and is what we show them; this is what gets typed
-- into the City's gazetteer box, because that box only recognizes its own
-- wording. A tester's "1437 Janneys Lane" finds nothing there; the City's
-- "1437 JANNEY'S LN" finds it at once. Null means we had no match and the
-- resident's own wording is all we have.
ALTER TABLE submission_attempts ADD COLUMN IF NOT EXISTS city_address TEXT;

CREATE INDEX IF NOT EXISTS sa_state_idx ON submission_attempts (submit_state, approved_at)
    WHERE submit_state IN ('queued', 'approved', 'filing');

-- ---------------------------------------------------------------------------
-- Who may open the gated prototype at all. Separate from `submitters`, which
-- records which *resident* filed a request: this is the front door, and its job
-- is keeping out passers-by while the authorization question with the City is
-- open. Sign-in is Firebase's; this table holds the account, its role and its links. The plaintext of nothing exists
-- only in the browser and in whatever the admin wrote down.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS portal_users (
    user_id         TEXT PRIMARY KEY,
    email           TEXT,                           -- an invitation, or a linked sign-in
    role            TEXT NOT NULL DEFAULT 'user',   -- admin | user
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_by      TEXT,
    last_login_at   TIMESTAMPTZ,
    disabled_at     TIMESTAMPTZ
);
-- A name the person chose to be shown to themselves — in the account chip
-- and on the account page. Optional, never shown on the public site: a score
-- someone chooses to show carries no name, and nothing here reaches the City.
ALTER TABLE portal_users ADD COLUMN IF NOT EXISTS display_name TEXT;
-- One door, Firebase's. A sign-in carries the uid, and for an account that
-- arrived that way we hold no email at all — Firebase does. An invited
-- address (email set by an administrator, no uid yet) is linked by the first
-- verified sign-in with that address, not duplicated.
ALTER TABLE portal_users ALTER COLUMN email DROP NOT NULL;
-- The password door is retired (2026-09-18); the hashes go with it.
ALTER TABLE portal_users DROP COLUMN IF EXISTS password_hash;
ALTER TABLE portal_users DROP COLUMN IF EXISTS salt;
ALTER TABLE portal_users ADD COLUMN IF NOT EXISTS firebase_uid   TEXT;
ALTER TABLE portal_users ADD COLUMN IF NOT EXISTS policy_version TEXT;   -- the data policy accepted
CREATE UNIQUE INDEX IF NOT EXISTS pu_firebase_uid_idx ON portal_users (firebase_uid) WHERE firebase_uid IS NOT NULL;
-- the original UNIQUE on email allows many NULLs, which is what we want.
-- Phase 1 dropped UNIQUE from the CREATE above, so only databases created
-- before 2026-09-15 had it. Same name as the constraint's own index: a no-op
-- where it exists, and it restores one address, one account everywhere else.
CREATE UNIQUE INDEX IF NOT EXISTS portal_users_email_key ON portal_users (email);

CREATE TABLE IF NOT EXISTS portal_sessions (
    token_hash      TEXT PRIMARY KEY,               -- the token itself lives in the cookie
    user_id         TEXT NOT NULL REFERENCES portal_users (user_id) ON DELETE CASCADE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at      TIMESTAMPTZ NOT NULL,
    revoked_at      TIMESTAMPTZ,
    user_agent      TEXT
);

CREATE INDEX IF NOT EXISTS ps_user_idx ON portal_sessions (user_id, expires_at DESC);

-- ---------------------------------------------------------------------------
-- Accounts, phase 2: a pointer from an account to a request.
--
-- A row is a case number and nothing the City already holds. `mine` is written
-- by the worker at the one moment it can be vouched for — when the City hands
-- back a case number for a request this account sent. `following` is anyone
-- saying "I care about this", and needs no proof.
--
-- Row-level security is on, and FORCED so it binds the table's owner too. The
-- application sets app.user_id and app.role at the start of each transaction
-- (see db.as_user); a handler that forgets to filter by account then gets
-- nothing rather than everything. Operators reading this table by hand need
-- the same: SELECT set_config('app.role', 'admin', false);
CREATE TABLE IF NOT EXISTS request_links (
    user_id             TEXT NOT NULL REFERENCES portal_users (user_id) ON DELETE CASCADE,
    service_request_id  TEXT NOT NULL,              -- the City's case number
    relation            TEXT NOT NULL CHECK (relation IN ('mine', 'following')),
    attempt_id          BIGINT REFERENCES submission_attempts (attempt_id) ON DELETE SET NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, service_request_id)
);
CREATE INDEX IF NOT EXISTS rl_case_idx ON request_links (service_request_id);

ALTER TABLE request_links ENABLE ROW LEVEL SECURITY;
ALTER TABLE request_links FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS own   ON request_links;
DROP POLICY IF EXISTS admin ON request_links;
CREATE POLICY own   ON request_links USING (user_id = current_setting('app.user_id', true));
CREATE POLICY admin ON request_links USING (current_setting('app.role', true) = 'admin');

-- The web service connects as a role that owns nothing, so that RLS applies
-- to it without FORCE having to carry the whole weight. The role is created
-- by an operator (it needs a password); these grants take effect the next
-- time the schema is applied after it exists, and cover tables created later.
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'alex311_app') THEN
    GRANT USAGE ON SCHEMA public TO alex311_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO alex311_app;
    GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO alex311_app;
    ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO alex311_app;
    ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO alex311_app;
  END IF;
END $$;

-- ---------------------------------------------------------------------------
-- Accounts, phase 3: the resident's own verdict on whether an issue was
-- addressed. One per account per request, editable. The score is a five-point
-- scale with NULL for "not sure"; the note is free text that is read by a
-- person and never shown publicly — there is no moderation here because
-- there is nothing public to moderate. `share_score` is stored now and
-- rendered by phase 4. `status_at_rating` is what the mirror said at the time,
-- because "still open, rated unresolved" and "closed, rated unresolved" are
-- different findings.
CREATE TABLE IF NOT EXISTS feedback (
    user_id             TEXT NOT NULL REFERENCES portal_users (user_id) ON DELETE CASCADE,
    service_request_id  TEXT NOT NULL,
    relation            TEXT NOT NULL,              -- mine | following, at the time
    score               SMALLINT CHECK (score BETWEEN 1 AND 5),
    note                TEXT,
    status_at_rating    TEXT,
    share_score         BOOLEAN NOT NULL DEFAULT false,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, service_request_id)
);
CREATE INDEX IF NOT EXISTS fb_case_idx ON feedback (service_request_id);

ALTER TABLE feedback ENABLE ROW LEVEL SECURITY;
ALTER TABLE feedback FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS own       ON feedback;
DROP POLICY IF EXISTS admin     ON feedback;
DROP POLICY IF EXISTS analytics ON feedback;
CREATE POLICY own   ON feedback USING (user_id = current_setting('app.user_id', true));
CREATE POLICY admin ON feedback USING (current_setting('app.role', true) = 'admin');
-- The public analytics reads this table in aggregate only. The handler names
-- this role for that one transaction and its SQL never selects `note`; a test
-- pins the second half, since the policy cannot.
CREATE POLICY analytics ON feedback FOR SELECT USING (current_setting('app.role', true) = 'analytics');

DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'alex311_app') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON feedback TO alex311_app;
  END IF;
END $$;

-- ---------------------------------------------------------------------------
-- Accounts, phase 4: a score a resident chose to show.
--
-- `share_score` is off by default and set per verdict. This policy lets any
-- reader — signed in or not, naming no account — see rows the resident opted
-- to share. It exposes the row; the public query selects the score, the
-- relation and the status at rating, and never the note or the account. A
-- test pins that, since a policy cannot. Nothing here ever shows a note:
-- there are no public notes, so there is nothing to moderate.
DROP POLICY IF EXISTS shared ON feedback;
CREATE POLICY shared ON feedback FOR SELECT USING (share_score);

-- ---------------------------------------------------------------------------
-- Watches: follow a request type, an address or several, or a drawn area.
-- A request link follows one case; a watch follows a kind of thing, and the
-- feed on My requests shows what the mirror has seen since the person last
-- looked that matches any of them. `spec` is JSON, shaped per kind (see
-- alex311.watches). An address is often a home and a polygon a block, so the
-- rows are personal: forced RLS like the other account tables, and they go
-- with the account (ON DELETE CASCADE).
CREATE TABLE IF NOT EXISTS watches (
    watch_id    BIGSERIAL PRIMARY KEY,
    user_id     TEXT NOT NULL REFERENCES portal_users (user_id) ON DELETE CASCADE,
    kind        TEXT NOT NULL CHECK (kind IN ('category', 'address', 'area')),
    label       TEXT NOT NULL,
    spec        JSONB NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS watches_user_idx ON watches (user_id, created_at DESC);

ALTER TABLE watches ENABLE ROW LEVEL SECURITY;
ALTER TABLE watches FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS own   ON watches;
DROP POLICY IF EXISTS admin ON watches;
CREATE POLICY own   ON watches USING (user_id = current_setting('app.user_id', true));
CREATE POLICY admin ON watches USING (current_setting('app.role', true) = 'admin');

DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'alex311_app') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON watches TO alex311_app;
    GRANT USAGE, SELECT ON SEQUENCE watches_watch_id_seq TO alex311_app;
  END IF;
END $$;

-- When the person last looked at their feed; everything the mirror has seen
-- or changed since then is "new" to them.
ALTER TABLE portal_users ADD COLUMN IF NOT EXISTS feed_seen_at TIMESTAMPTZ;
-- the feed's time filter
CREATE INDEX IF NOT EXISTS sr_first_seen_idx ON service_requests (first_seen_at DESC);
CREATE INDEX IF NOT EXISTS sr_last_updated_idx ON service_requests (last_updated_datetime DESC);

-- The daily digest (alex311.digest): an address the person confirmed, the
-- last time a digest went out (its own mark, apart from feed_seen_at), and a
-- failure count so a dead address switches itself off.
ALTER TABLE portal_users ADD COLUMN IF NOT EXISTS digest_email        TEXT;
ALTER TABLE portal_users ADD COLUMN IF NOT EXISTS digest_confirmed_at TIMESTAMPTZ;
ALTER TABLE portal_users ADD COLUMN IF NOT EXISTS digest_sent_at      TIMESTAMPTZ;
ALTER TABLE portal_users ADD COLUMN IF NOT EXISTS digest_failures     INTEGER NOT NULL DEFAULT 0;

-- Photos on a report (alex311.photos): up to three per request, re-encoded
-- (EXIF and GPS dropped), held as bytes here until the City has filed the
-- request, then purged the way the contact details are. `photo_note` says
-- what happened to them at the City's File Upload step.
CREATE TABLE IF NOT EXISTS attempt_photos (
    photo_id    BIGSERIAL PRIMARY KEY,
    attempt_id  BIGINT NOT NULL REFERENCES submission_attempts (attempt_id) ON DELETE CASCADE,
    file_name   TEXT NOT NULL,
    bytes       INTEGER NOT NULL,
    data        BYTEA,                              -- NULL once purged
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    purged_at   TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS attempt_photos_attempt_idx ON attempt_photos (attempt_id);
ALTER TABLE submission_attempts ADD COLUMN IF NOT EXISTS photo_note TEXT;

DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'alex311_app') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON attempt_photos TO alex311_app;
    GRANT USAGE, SELECT ON SEQUENCE attempt_photos_photo_id_seq TO alex311_app;
  END IF;
END $$;

-- Push notifications (alex311.push): the devices an account has the iOS app
-- on, and, per link, the status the person was last told about — a push goes
-- out when the mirror's status differs from it. A device token is personal
-- (it reaches one phone): forced RLS, gone with the account.
CREATE TABLE IF NOT EXISTS push_devices (
    device_id     BIGSERIAL PRIMARY KEY,
    user_id       TEXT NOT NULL REFERENCES portal_users (user_id) ON DELETE CASCADE,
    token         TEXT NOT NULL UNIQUE,              -- APNs device token, hex
    environment   TEXT NOT NULL CHECK (environment IN ('production', 'sandbox')),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    disabled_at   TIMESTAMPTZ                        -- Apple said the token is gone
);
CREATE INDEX IF NOT EXISTS push_devices_user_idx ON push_devices (user_id);

ALTER TABLE push_devices ENABLE ROW LEVEL SECURITY;
ALTER TABLE push_devices FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS own   ON push_devices;
DROP POLICY IF EXISTS admin ON push_devices;
CREATE POLICY own   ON push_devices USING (user_id = current_setting('app.user_id', true));
CREATE POLICY admin ON push_devices USING (current_setting('app.role', true) = 'admin');

DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'alex311_app') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON push_devices TO alex311_app;
    GRANT USAGE, SELECT ON SEQUENCE push_devices_device_id_seq TO alex311_app;
  END IF;
END $$;

ALTER TABLE request_links ADD COLUMN IF NOT EXISTS notified_status TEXT;

-- The six-digit sign-in code (alex311.signin_code). No address, no code and
-- no readable oobCode are stored: a keyed hash of the address, a keyed hash
-- of (address, code), and the link's oobCode sealed under a key derived from
-- the server secret and the code itself. Fifteen minutes, five wrong tries,
-- one use; a new link for the address replaces the row.
CREATE TABLE IF NOT EXISTS signin_codes (
    email_key   TEXT PRIMARY KEY,
    code_hash   TEXT NOT NULL,
    oob_sealed  TEXT NOT NULL,
    expires_at  TIMESTAMPTZ NOT NULL,
    wrong       INTEGER NOT NULL DEFAULT 0,
    used_at     TIMESTAMPTZ,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'alex311_app') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON signin_codes TO alex311_app;
  END IF;
END $$;

-- The fast refresh (alex311.refresh, every 15 minutes) asks the City about
-- the cases people sent or follow. `refreshed_at` is when a link's case was
-- last asked about — kept on the link because a case the City does not know
-- yet has no row in service_requests to keep it on.
ALTER TABLE request_links ADD COLUMN IF NOT EXISTS refreshed_at TIMESTAMPTZ;

-- The registry as data (alex311.registry_store) and the nightly walk that
-- keeps it true (alex311.walk). Neither table holds anything about a person:
-- they describe the City's form.
--
-- wizard_walks: one row per walk of one request type — what the City's form
-- rendered and what each answer did. Kept as history; the newest believable
-- row per type is what the next registry is built from.
CREATE TABLE IF NOT EXISTS wizard_walks (
    walk_id       BIGSERIAL PRIMARY KEY,
    service_code  TEXT NOT NULL,
    service_name  TEXT NOT NULL,
    walked_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    ok            BOOLEAN NOT NULL,                 -- the walk ran to the end of the questions
    suspect       BOOLEAN NOT NULL DEFAULT false,   -- lost what an earlier walk saw; not believed until seen twice
    changes       JSONB NOT NULL DEFAULT '[]',      -- against the walk in use before it
    result        JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS wizard_walks_code_idx ON wizard_walks (service_code, walked_at DESC);

-- registry_versions: every registry this site has used or been offered.
-- Exactly one is 'active' (none = the file shipped in the image is in use).
-- 'proposed' waits for an administrator; adopting one retires the active.
CREATE TABLE IF NOT EXISTS registry_versions (
    version     TEXT PRIMARY KEY,                   -- fingerprint of the content
    status      TEXT NOT NULL CHECK (status IN ('proposed', 'active', 'retired', 'dismissed')),
    registry    JSONB NOT NULL,
    changes     JSONB NOT NULL DEFAULT '[]',        -- against the registry in use when it was built
    note        TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    decided_at  TIMESTAMPTZ,
    decided_by  TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS registry_versions_one_active
    ON registry_versions ((status)) WHERE status = 'active';

DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'alex311_app') THEN
    GRANT SELECT ON wizard_walks TO alex311_app;
    GRANT SELECT, UPDATE ON registry_versions TO alex311_app;
  END IF;
END $$;

-- History of the report form. Three things, none of which is ever deleted:
--   registry_versions  every registry this site has used or been offered, whole
--   registry_events    an append-only log: when each was offered, put in use,
--                      taken out of use, or dismissed, and by whom — so "what
--                      did the form ask on a given day" has an answer even when
--                      a version was in use more than once
--   submission_attempts.registry_version  the version a report was written
--                      against, so its answers can be read beside the questions
--                      that were actually asked
CREATE TABLE IF NOT EXISTS registry_events (
    event_id    BIGSERIAL PRIMARY KEY,
    at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    version     TEXT NOT NULL,
    event       TEXT NOT NULL CHECK (event IN ('baseline', 'proposed', 'adopted', 'replaced', 'dismissed', 'withdrawn')),
    by          TEXT,
    detail      JSONB NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS registry_events_at_idx ON registry_events (at);
ALTER TABLE submission_attempts ADD COLUMN IF NOT EXISTS registry_version TEXT;

-- Kept means kept, for every role including the owner the jobs run as: a
-- trigger refuses to delete or rewrite. Removing history is then a deliberate
-- act (dropping the trigger), never a side effect of a query.
CREATE OR REPLACE FUNCTION registry_history_is_kept() RETURNS trigger AS $$
BEGIN
  IF TG_OP = 'UPDATE' AND TG_TABLE_NAME = 'registry_versions' THEN
    -- its state may move (proposed, active, retired); what it says may not
    IF NEW.version <> OLD.version OR NEW.registry IS DISTINCT FROM OLD.registry
       OR NEW.created_at <> OLD.created_at THEN
      RAISE EXCEPTION 'a stored registry version is never rewritten (%)', OLD.version;
    END IF;
    RETURN NEW;
  END IF;
  RAISE EXCEPTION 'the history of the report form is kept: % on % is not allowed', TG_OP, TG_TABLE_NAME;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS kept ON registry_versions;
CREATE TRIGGER kept BEFORE UPDATE OR DELETE ON registry_versions
    FOR EACH ROW EXECUTE FUNCTION registry_history_is_kept();
DROP TRIGGER IF EXISTS kept ON registry_events;
CREATE TRIGGER kept BEFORE UPDATE OR DELETE ON registry_events
    FOR EACH ROW EXECUTE FUNCTION registry_history_is_kept();
DROP TRIGGER IF EXISTS kept ON wizard_walks;
CREATE TRIGGER kept BEFORE UPDATE OR DELETE ON wizard_walks
    FOR EACH ROW EXECUTE FUNCTION registry_history_is_kept();
DROP TRIGGER IF EXISTS kept_whole ON registry_versions;
CREATE TRIGGER kept_whole BEFORE TRUNCATE ON registry_versions
    FOR EACH STATEMENT EXECUTE FUNCTION registry_history_is_kept();
DROP TRIGGER IF EXISTS kept_whole ON registry_events;
CREATE TRIGGER kept_whole BEFORE TRUNCATE ON registry_events
    FOR EACH STATEMENT EXECUTE FUNCTION registry_history_is_kept();
DROP TRIGGER IF EXISTS kept_whole ON wizard_walks;
CREATE TRIGGER kept_whole BEFORE TRUNCATE ON wizard_walks
    FOR EACH STATEMENT EXECUTE FUNCTION registry_history_is_kept();

-- And the web service's role is not given the means in the first place (the
-- blanket grant above would otherwise hand it UPDATE and DELETE on everything).
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'alex311_app') THEN
    REVOKE ALL ON registry_versions, registry_events, wizard_walks FROM alex311_app;
    GRANT SELECT, INSERT, UPDATE ON registry_versions TO alex311_app;   -- adopt, dismiss, the baseline
    GRANT SELECT, INSERT ON registry_events TO alex311_app;             -- append only
    GRANT SELECT ON wizard_walks TO alex311_app;
    GRANT USAGE, SELECT ON SEQUENCE registry_events_event_id_seq TO alex311_app;
  END IF;
END $$;

-- Issue threads (alex311.threads): what people said about whether two
-- requests are about the same thing. One row per person per pair, the pair
-- stored in sorted order so (A,B) and (B,A) are the same row. Goes with the
-- account; nothing else about the person is here.
CREATE TABLE IF NOT EXISTS thread_feedback (
    user_id     TEXT NOT NULL REFERENCES portal_users (user_id) ON DELETE CASCADE,
    case_a      TEXT NOT NULL,
    case_b      TEXT NOT NULL,
    related     BOOLEAN NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, case_a, case_b),
    CHECK (case_a < case_b)
);
CREATE INDEX IF NOT EXISTS thread_feedback_a_idx ON thread_feedback (case_a);
CREATE INDEX IF NOT EXISTS thread_feedback_b_idx ON thread_feedback (case_b);
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'alex311_app') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON thread_feedback TO alex311_app;
  END IF;
END $$;

-- Support (alex311.db.set_stance): a signed-in person's view of somebody
-- else's request — "I support this" or "I do not" — one per person per
-- request, shown to everyone only as counts. No text: a public note would
-- need moderation (decided 2026-09-15), a count does not. Goes with the
-- account.
CREATE TABLE IF NOT EXISTS request_stances (
    user_id             TEXT NOT NULL REFERENCES portal_users (user_id) ON DELETE CASCADE,
    service_request_id  TEXT NOT NULL,
    stance              TEXT NOT NULL CHECK (stance IN ('support', 'oppose')),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, service_request_id)
);
CREATE INDEX IF NOT EXISTS request_stances_case_idx ON request_stances (service_request_id);
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'alex311_app') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON request_stances TO alex311_app;
  END IF;
END $$;

-- Linked apps (alex311.abuse.LINKED_CLIENTS). An app such as BumpyRide files
-- through /submit/api on a signed-in person's behalf and names itself in the
-- X-Client header. The header is recorded on every attempt, granted or not;
-- the higher per-submitter volume limits apply only when an administrator has
-- also granted that app to the account. Both columns are additive and safe to
-- add before the code that uses them.
ALTER TABLE submission_attempts ADD COLUMN IF NOT EXISTS client TEXT;
ALTER TABLE portal_users ADD COLUMN IF NOT EXISTS linked_clients TEXT[] NOT NULL DEFAULT '{}';
