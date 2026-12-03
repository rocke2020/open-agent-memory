CREATE TABLE conversation_batches (
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    batch_id bigint GENERATED ALWAYS AS IDENTITY,
    conversation_id text NOT NULL,
    state text NOT NULL CHECK (state IN ('pending', 'frozen', 'done')),
    max_turns bigint NOT NULL CHECK (max_turns > 0),
    idle_seconds bigint NOT NULL CHECK (idle_seconds > 0),
    max_estimated_tokens bigint NOT NULL CHECK (max_estimated_tokens > 0),
    due_at timestamptz NOT NULL,
    blocked_reason text,
    PRIMARY KEY (tenant_id, user_id, batch_id),
    FOREIGN KEY (tenant_id, user_id) REFERENCES users (tenant_id, user_id)
);
CREATE UNIQUE INDEX conversation_batches_open_idx
    ON conversation_batches (tenant_id, user_id, conversation_id) WHERE state = 'pending';
CREATE INDEX conversation_batches_due_idx
    ON conversation_batches (due_at, batch_id) WHERE state <> 'done';
CREATE INDEX conversation_batches_order_idx
    ON conversation_batches (tenant_id, user_id, conversation_id, batch_id) WHERE state <> 'done';

CREATE TABLE conversation_turns (
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    turn_id text NOT NULL,
    batch_id bigint NOT NULL,
    conversation_id text NOT NULL,
    idempotency_key text NOT NULL,
    principal_id text NOT NULL,
    request_hash bytea NOT NULL CHECK (octet_length(request_hash) = 32),
    position bigint GENERATED ALWAYS AS IDENTITY,
    received_at timestamptz NOT NULL,
    messages bytea,
    pending_bytes bigint GENERATED ALWAYS AS (COALESCE(octet_length(messages), 0)) STORED,
    estimated_units bigint NOT NULL CHECK (estimated_units >= 0),
    withdrawn boolean NOT NULL DEFAULT false,
    PRIMARY KEY (tenant_id, user_id, turn_id),
    UNIQUE (tenant_id, user_id, conversation_id, idempotency_key),
    FOREIGN KEY (tenant_id, user_id, batch_id)
        REFERENCES conversation_batches (tenant_id, user_id, batch_id),
    FOREIGN KEY (tenant_id, principal_id) REFERENCES principals (tenant_id, principal_id),
    CHECK (messages IS NULL OR pending_bytes > 0)
);
CREATE INDEX conversation_turns_pending_idx
    ON conversation_turns (tenant_id, user_id, batch_id, position) WHERE messages IS NOT NULL;

CREATE TABLE conversation_turn_parts (
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    turn_id text NOT NULL,
    accepted_seq bigint NOT NULL,
    operation_id text NOT NULL,
    source_id text NOT NULL,
    PRIMARY KEY (tenant_id, user_id, turn_id, accepted_seq),
    FOREIGN KEY (tenant_id, user_id, turn_id)
        REFERENCES conversation_turns (tenant_id, user_id, turn_id),
    FOREIGN KEY (tenant_id, user_id, operation_id)
        REFERENCES operations (tenant_id, user_id, operation_id),
    FOREIGN KEY (tenant_id, user_id, source_id)
        REFERENCES sources (tenant_id, user_id, source_id)
);

DO $policies$
DECLARE table_name text;
BEGIN
    FOREACH table_name IN ARRAY ARRAY['conversation_batches','conversation_turns','conversation_turn_parts'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', table_name);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', table_name);
        EXECUTE format('CREATE POLICY scoped_content ON %I FOR ALL TO oam_content '
            || 'USING (oam_user_visible(tenant_id,user_id)) '
            || 'WITH CHECK (oam_user_visible(tenant_id,user_id))', table_name);
    END LOOP;
END
$policies$;
GRANT SELECT, INSERT, UPDATE ON conversation_batches, conversation_turns TO oam_content;
GRANT SELECT, INSERT ON conversation_turn_parts TO oam_content;

-- The queue role discovers eligible IDs only. Originals stay behind scoped content RLS.
GRANT SELECT (tenant_id, user_id, conversation_id, batch_id, state, due_at)
    ON conversation_batches TO oam_queue_owner;
CREATE POLICY discover_conversation_batches ON conversation_batches
    FOR SELECT TO oam_queue_owner USING (true);
GRANT SELECT (tenant_id, user_id, state) ON users TO oam_queue_owner;
CREATE POLICY discover_active_conversation_users ON users
    FOR SELECT TO oam_queue_owner USING (state = 'active');

CREATE FUNCTION oam_due_conversation_batches()
RETURNS TABLE (tenant_id text, user_id text, batch_id bigint)
LANGUAGE sql
STABLE SECURITY DEFINER
SET search_path = pg_catalog
AS $function$
    SELECT b.tenant_id, b.user_id, b.batch_id
    FROM public.conversation_batches AS b
    JOIN public.users AS u ON (u.tenant_id, u.user_id) = (b.tenant_id, b.user_id)
    WHERE u.state = 'active' AND b.state <> 'done' AND b.due_at <= statement_timestamp()
      AND NOT EXISTS (
        SELECT 1 FROM public.conversation_batches AS prior
        WHERE (prior.tenant_id, prior.user_id, prior.conversation_id) =
              (b.tenant_id, b.user_id, b.conversation_id)
          AND prior.state <> 'done' AND prior.batch_id < b.batch_id
      )
    ORDER BY b.due_at, b.batch_id
    LIMIT 16
$function$;
ALTER FUNCTION oam_due_conversation_batches() OWNER TO oam_queue_owner;
REVOKE ALL ON FUNCTION oam_due_conversation_batches() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION oam_due_conversation_batches() TO oam_queue;

-- A worker takes the same settings snapshot as API source admission without
-- acquiring UPDATE privilege on deployment settings.
CREATE FUNCTION oam_lock_memory_settings()
RETURNS TABLE (revision bigint, overrides jsonb)
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog
AS $function$
    SELECT s.revision, s.overrides FROM public.memory_settings AS s
    WHERE s.singleton FOR SHARE
$function$;
ALTER FUNCTION oam_lock_memory_settings() OWNER TO oam_api;
REVOKE ALL ON FUNCTION oam_lock_memory_settings() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION oam_lock_memory_settings() TO oam_content;
