"""Which model a recorded run counts for: one name per model, one model per run."""

DDL = """
CREATE TABLE effect_sql_migrations(migration_id INTEGER PRIMARY KEY);
INSERT INTO effect_sql_migrations VALUES(164);
CREATE TABLE orchestration_v2_projection_runs(
 run_id TEXT PRIMARY KEY, thread_id TEXT, ordinal INTEGER, status TEXT,
 requested_at TEXT, completed_at TEXT, payload_json TEXT);
CREATE UNIQUE INDEX orchestration_v2_projection_runs_thread_ordinal_idx
 ON orchestration_v2_projection_runs(thread_id,ordinal);
CREATE TABLE orchestration_v2_projection_provider_turns(
 thread_id TEXT, run_attempt_id TEXT, ordinal INTEGER, payload_json TEXT);
CREATE INDEX orchestration_v2_projection_provider_turns_attempt_idx
 ON orchestration_v2_projection_provider_turns(run_attempt_id);
CREATE TABLE orchestration_v2_projection_threads(
 thread_id TEXT PRIMARY KEY, project_id TEXT, payload_json TEXT);
CREATE TABLE orchestration_v2_projection_turn_items(
 thread_id TEXT, run_id TEXT, node_id TEXT, type TEXT, status TEXT,
 updated_at TEXT, ordinal INTEGER, turn_item_id TEXT, payload_json TEXT);
CREATE INDEX orchestration_v2_projection_turn_items_failed_error_idx
 ON orchestration_v2_projection_turn_items
 (thread_id,run_id,node_id,updated_at DESC,ordinal DESC,turn_item_id DESC)
 WHERE type='error' AND status='failed';
"""


# --- T3 deletes old steps ---------------------------------------------------------------
