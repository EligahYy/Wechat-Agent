"""Short-lived thread-owned connections and atomic, versioned migrations."""

from importlib.resources import files
from pathlib import Path
import sqlite3
from ..identities import is_person_identifier


SCHEMA_VERSION = 38


def open_db(path: Path) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA journal_mode=WAL")
    except BaseException:
        conn.close()
        raise
    return conn


def open_existing_db(path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    """Runtime requests use an existing database; only explicit startup may create it."""
    mode = "ro" if readonly else "rw"
    conn = sqlite3.connect(Path(path).resolve().as_uri() + f"?mode={mode}", uri=True, timeout=15)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
    except BaseException:
        conn.close()
        raise
    return conn


def _execute_script(conn: sqlite3.Connection, script: str) -> None:
    # executescript() would commit the caller's migration before running it.
    statement = ""
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            conn.execute(statement)
            statement = ""
    if statement.strip():
        raise ValueError("incomplete_migration_statement")


def _run_sql_migration(conn: sqlite3.Connection, name: str) -> None:
    path = files("wechat_agent.storage").joinpath("migrations", name)
    _execute_script(conn, path.read_text(encoding="utf-8"))


def _reconcile_profile_agent_v23(conn: sqlite3.Connection) -> None:
    # Two incompatible layouts used version 23. The cutover in 023 clears generated
    # profiles, so only replay it on a positively identified pre-Agent layout.
    objects = {row[0]: row[1] for row in conn.execute("SELECT name, type FROM sqlite_master")}
    agent_objects = {
        "archive_changes": "table", "agent_receipts": "table", "agent_work": "table",
        "agent_outcomes": "table", "agent_runs": "table", "agent_attempts": "table",
        "agent_snapshot_sources": "table", "agent_provider_backoff": "table",
        "agent_field_changes": "table", "resolved_snapshots": "view",
        "agent_message_created": "trigger", "agent_message_changed": "trigger",
        "agent_message_deleted": "trigger", "agent_attachment_created": "trigger",
        "archive_changes_scope": "index", "archive_changes_material": "index",
        "archive_revoke_target": "index", "agent_attempts_retry": "index",
    }
    if all(objects.get(name) == kind for name, kind in agent_objects.items()):
        if "lookup_json" in {row[1] for row in conn.execute("PRAGMA table_info(agent_receipts)")}:
            return
    legacy_tables = ("analysis_watermarks", "customer_fact_ledger",
                     "fact_conflicts", "contact_conversation_exclusions")
    if agent_objects.keys().isdisjoint(objects) and all(objects.get(t) == "table" for t in legacy_tables):
        _run_sql_migration(conn, "023_profile_agent.sql")
        return
    raise RuntimeError("database_schema_23_unrecognized: incomplete or mixed profile Agent schema")


_MIGRATIONS = (
    (1, "001_archive.sql"),
    (2, "002_source_sync.sql"),
    (3, "003_operations.sql"),
    (4, "004_identity_integrity.sql"),
    (5, "005_contact_names.sql"),
    (6, "006_import_previews.sql"),
    (7, "007_context_snapshots.sql"),
    (8, "008_model_calls.sql"),
    (9, "009_model_settings.sql"),
    (10, "010_business_scope.sql"),
    (11, "011_message_query_indexes.sql"),
    (12, "012_profile_publication.sql"),
    (13, "013_manual_profiles.sql"),
    (14, "014_model_budget_reviews.sql"),
    (15, "015_operation_reports.sql"),
    (16, "016_history_checkpoints.sql"),
    (17, "017_output_refinements.sql"),
    (18, "018_analysis_execution.sql"),
    (19, "019_organization_recovery.sql"),
    (20, "020_message_relevance.sql"),
    (21, "021_fact_ledger.sql"),
    (22, "022_phase1_purity_and_batches.sql"),
    (23, "023_profile_agent.sql"),
    (24, _reconcile_profile_agent_v23),
    (25, "024_merchant_cards.sql"),
    (26, "025_v2_stage_and_role_hint.sql"),
    (27, "026_follow_up_management.sql"),
    (28, "027_v2_cleanup_and_indexes.sql"),
    (29, "028_contact_role_auto.sql"),
    (30, "029_merchant_timeline_and_todos.sql"),
    (31, "030_preshipment_eu_fh_batches.sql"),
    (32, "031_analysis_version_and_auto_pipeline.sql"),
    (33, "032_cleanup_zero_msg_icebreaks.sql"),
    (34, "033_merge_invalid_into_paused.sql"),
    (35, "034_ordered_pool_and_direct_todos.sql"),
    (36, "035_contact_notes_and_company_links.sql"),
    (37, "036_purged_contacts.sql"),
    (38, "037_five_stage_and_wave_model.sql"),
)


def migrate(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        raise RuntimeError("migration_requires_idle_connection")
    conn.create_function("wechat_person_id_valid", 1, lambda value: int(is_person_identifier(value)), deterministic=True)
    try:
        fast_row = conn.execute("SELECT version FROM schema_version WHERE singleton=1").fetchone()
    except sqlite3.OperationalError:
        fast_row = None
    if fast_row is not None:
        if fast_row[0] > SCHEMA_VERSION:
            raise RuntimeError("database_schema_newer_than_app")
        if fast_row[0] == SCHEMA_VERSION:
            return
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE IF NOT EXISTS schema_version (
                        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                        version INTEGER NOT NULL CHECK(version>0))""")
        row = conn.execute("SELECT version FROM schema_version WHERE singleton=1").fetchone()
        current = row[0] if row else 0
        if current > SCHEMA_VERSION:
            raise RuntimeError("database_schema_newer_than_app")
        for version, migration in _MIGRATIONS:
            if version <= current:
                continue
            if callable(migration):
                migration(conn)
            else:
                _run_sql_migration(conn, migration)
            conn.execute("""INSERT INTO schema_version(singleton, version) VALUES (1, ?)
                            ON CONFLICT(singleton) DO UPDATE SET version=excluded.version""", (version,))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
