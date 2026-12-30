"""Journal DDL and grant-binding column tables.

Part of the Journal; see bridge/journal.py.
"""

from __future__ import annotations


_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS identity (
    -- single-row table; id is always 1
    id               INTEGER PRIMARY KEY CHECK (id = 1),
    schema_version   INTEGER NOT NULL,
    game             TEXT NOT NULL,
    seed             TEXT NOT NULL,
    team             INTEGER NOT NULL,
    slot             TEXT NOT NULL,
    save_attestation TEXT,
    bound_at         REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS receipts (
    idx            INTEGER PRIMARY KEY,   -- server list index (authoritative)
    item_id        INTEGER NOT NULL,
    location_id    INTEGER NOT NULL,
    sender_player  INTEGER NOT NULL,
    flags          INTEGER NOT NULL,
    received_at    REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS checks (
    location_id  INTEGER PRIMARY KEY,
    state        TEXT NOT NULL,
    first_seen   REAL NOT NULL,
    updated_at   REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS deliveries (
    delivery_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_idx   INTEGER NOT NULL,
    item_id       INTEGER NOT NULL,
    state         TEXT NOT NULL,
    intent_at     REAL NOT NULL,
    resolved_at   REAL,
    detail        TEXT
);

-- Append-only log of things the bridge refuses to act on and surfaces to the
-- operator: unknown AP ids, a nonempty observed inventory with an empty
-- journal, ambiguous deliveries, etc. Writing here is never an action on the
-- game or server; it is a fail-closed record.
CREATE TABLE IF NOT EXISTS quarantine (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    kind      TEXT NOT NULL,
    detail    TEXT NOT NULL,
    logged_at REAL NOT NULL
);

-- Accepted acquisition-experiment events. Each row records that a specific,
-- gated in-game acquisition event (identified by a stable per-run event_key)
-- was accepted and bound to one AP location check. The event_key is the PRIMARY
-- KEY so re-seeing the same event (a replay, a reconnect, a re-poll) is
-- idempotent and can never create a second accepted event. This table is
-- written in the SAME transaction that marks the check pending (see
-- accept_event_and_mark_pending), so a crash can never leave an accepted event
-- without its pending check or vice versa.
CREATE TABLE IF NOT EXISTS accepted_events (
    event_key    TEXT PRIMARY KEY,   -- stable per-run event identity
    location_id  INTEGER NOT NULL,   -- the AP location the event mapped to
    item_id      INTEGER,            -- in-game container/item id (diagnostic)
    detail       TEXT,               -- human-readable provenance (no secrets)
    accepted_at  REAL NOT NULL,
    -- Durable acquisition authorization binding written in the SAME transaction
    -- as the acceptance (see accept_event_and_mark_pending). A canonical token
    -- derived from the operator save ATTESTATION (not runtime proof) plus the
    -- run/seed/team/slot/writer binding that authorised this live acceptance. It
    -- is what a later LIVE reconnect must present UNCHANGED to be allowed to
    -- resend the pending check. NULL means a legacy acceptance recorded before
    -- this column existed: it carries NO durable authorization and must NEVER be
    -- silently upgraded to new authority (replay fails closed).
    acq_binding  TEXT
);
"""


# --- optional grant-binding columns of ``deliveries`` (added only by init_grant_binding) ---
#
# ``grant_bound`` is 0 for ordinary bookkeeping rows and 1 for a row carrying a complete immutable binding. The
# ``gb_*`` columns hold that binding (receipt tuple, identity, operator/run/build binding, authorization
# reference and the descriptor and binding segments) so a later read can re-derive the segment and detect drift.
# Each entry is ``(column_name, column_type)``. ``grant_bound`` has a CHECK; the other cells are nullable and
# re-validated on read.
_GRANT_BINDING_COLUMNS: tuple[tuple[str, str], ...] = (
    ("grant_bound", "INTEGER NOT NULL DEFAULT 0 CHECK (grant_bound IN (0, 1))"),
    # immutable receipt tuple captured at intent time
    ("gb_receipt_item_id", "INTEGER"),
    ("gb_receipt_location_id", "INTEGER"),
    ("gb_receipt_sender_player", "INTEGER"),
    ("gb_receipt_flags", "INTEGER"),
    # complete bound identity captured at intent time (advisory attestation included)
    ("gb_identity_schema_version", "INTEGER"),
    ("gb_identity_game", "TEXT"),
    ("gb_identity_seed", "TEXT"),
    ("gb_identity_team", "INTEGER"),
    ("gb_identity_slot", "TEXT"),
    ("gb_identity_save_attestation", "TEXT"),
    # operator/run/build binding (the operator assertion is gb_operator_attestation)
    ("gb_operator_attestation", "TEXT"),
    ("gb_run_token", "TEXT"),
    ("gb_seed", "TEXT"),
    ("gb_team", "TEXT"),
    ("gb_slot", "TEXT"),
    ("gb_exe_sha256", "TEXT"),
    ("gb_loader_sha256", "TEXT"),
    ("gb_code_pointer_hex", "TEXT"),
    # the separate operator authorization reference (not the assertion, not authority)
    ("gb_operator_authorization_ref", "TEXT"),
    # the fixed grant-descriptor canonical segment and the whole binding segment
    ("gb_descriptor_segment", "TEXT"),
    ("gb_binding_segment", "TEXT"),
    # --- transport status of the one-shot native attempt (same row) ----
    # Written only by record_transport_publication and record_transport_response, so a plain grant-bound INTENT
    # keeps them NULL. ``tr_status`` is the transport phase (CHECK-constrained), ``tr_published`` whether the
    # single request was published, ``tr_attempt_key`` the durable key the request carried.
    ("tr_status", "TEXT CHECK (tr_status IN "
                  "('published', 'completed', 'refused', 'ambiguous'))"),
    ("tr_published", "INTEGER CHECK (tr_published IN (0, 1))"),
    ("tr_attempt_key", "TEXT"),
    ("tr_sequence", "INTEGER"),
    ("tr_native_requested", "INTEGER CHECK (tr_native_requested IN (0, 1))"),
    ("tr_detail", "TEXT"),
)

# The gb_* columns that together carry the immutable binding. A bound row must have every one present and
# well-typed; a partial row fails closed on read. The advisory attestation is nullable and the tr_* transport
# cells are not part of the binding, so both are excluded.
_GRANT_BINDING_REQUIRED_CELLS: tuple[str, ...] = tuple(
    name
    for name, _ in _GRANT_BINDING_COLUMNS
    if name.startswith("gb_") and name != "gb_identity_save_attestation"
)

# AttemptBinding attribute names paired with their columns, in canonical order.
_GB_BINDING_FIELD_COLUMNS: tuple[tuple[str, str], ...] = (
    ("operator_attestation", "gb_operator_attestation"),
    ("run_token", "gb_run_token"),
    ("seed", "gb_seed"),
    ("team", "gb_team"),
    ("slot", "gb_slot"),
    ("exe_sha256", "gb_exe_sha256"),
    ("loader_sha256", "gb_loader_sha256"),
    ("code_pointer_hex", "gb_code_pointer_hex"),
)


_SAVE_TRACKING_TABLES = ("save_tracking", "save_events", "save_transitions", "save_fingerprint", "save_boots")
_SAVE_TRACKING_SCHEMA = """
CREATE TABLE IF NOT EXISTS save_tracking (
    delivery_id  INTEGER PRIMARY KEY,   -- deliveries.delivery_id (a DELIVERED row)
    receipt_idx  INTEGER NOT NULL,
    boot_id      TEXT,                  -- observer boot of the delivery (NULL = untracked)
    save_state   TEXT NOT NULL,
    reason       TEXT,
    save_seq     INTEGER,
    save_slot    INTEGER,
    saved_at     REAL,
    stamped_at   REAL NOT NULL,
    updated_at   REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS save_events (
    boot_id      TEXT NOT NULL,
    kind         TEXT NOT NULL,         -- 'save' | 'load'
    seq          INTEGER NOT NULL,
    slot         INTEGER,
    game_time    REAL NOT NULL,         -- Lua os.time() of the completion
    observed_at  REAL NOT NULL,
    PRIMARY KEY (boot_id, kind, seq)
);
CREATE TABLE IF NOT EXISTS save_transitions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery_id  INTEGER NOT NULL,
    receipt_idx  INTEGER NOT NULL,
    old_state    TEXT,
    new_state    TEXT NOT NULL,
    reason       TEXT,
    at           REAL NOT NULL
);
-- A boot is COMPLETE when the runner saw it end (a newer boot, or observer.json stale while
-- watching): only then is its save log known to be whole and its unsaved rows re-deliverable.
CREATE TABLE IF NOT EXISTS save_boots (
    boot_id      TEXT PRIMARY KEY,
    complete     INTEGER NOT NULL,
    reason       TEXT,
    updated_at   REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS save_fingerprint (
    id           INTEGER PRIMARY KEY CHECK (id = 1),
    fingerprint  TEXT NOT NULL,         -- canonical JSON
    boot_id      TEXT,
    recorded_at  REAL NOT NULL
);
"""
# Per-slot snapshot tables, deliberately not in _SAVE_TRACKING_TABLES so an older journal still opens:
#   save_slot_snapshots: receipts in the game state when the slot was last saved (JSON list)
#   save_lost:           receipts absent from the game state after a load rolled it back (lost_since = load time);
#                        a later DELIVERED row (resolved_at >= lost_since) restores it
#   save_load_modes:     per load event, whether the loaded slot's snapshot was known
_SLOT_SNAPSHOT_SCHEMA = """
CREATE TABLE IF NOT EXISTS save_slot_snapshots (
    slot         INTEGER PRIMARY KEY,
    boot_id      TEXT,
    seq          INTEGER,
    game_time    REAL NOT NULL,
    receipts     TEXT NOT NULL,
    updated_at   REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS save_lost (
    receipt_idx  INTEGER PRIMARY KEY,
    lost_since   REAL NOT NULL,
    slot         INTEGER,
    boot_id      TEXT
);
CREATE TABLE IF NOT EXISTS save_load_modes (
    boot_id      TEXT NOT NULL,
    seq          INTEGER NOT NULL,
    known        INTEGER NOT NULL,
    PRIMARY KEY (boot_id, seq)
);
"""
