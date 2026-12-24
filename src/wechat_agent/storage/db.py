"""Short-lived thread-owned connections and atomic, versioned migrations."""

from importlib.resources import files
from pathlib import Path
import sqlite3
from ..identities import is_person_identifier


SCHEMA_VERSION = 45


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



def _migrate_v43_cloud_multi_region_and_memory_ledger(conn: sqlite3.Connection) -> None:
    """Schema 43: Apply 043_cloud_multi_region_and_collectors.sql and 0-Token bootstrap CompanyMemoryDoc
    plus last_analyzed_ingest_seq / conversation_watermarks.last_scanned_ingest_seq for existing records.
    """
    from ..v2.memory_ledger import bootstrap_company_memory_doc

    _run_sql_migration(conn, "043_cloud_multi_region_and_collectors.sql")

    max_seq = int(conn.execute("SELECT COALESCE(MAX(ingest_seq), 0) FROM messages").fetchone()[0] or 0)
    if max_seq > 0:
        conn.execute(
            """
            UPDATE conversation_watermarks
            SET last_scanned_ingest_seq = COALESCE(
                (
                    SELECT m.ingest_seq FROM messages m
                    WHERE m.account_id = conversation_watermarks.account_id
                      AND m.message_id = conversation_watermarks.last_scanned_msg_id
                ),
                0
            )
            WHERE last_scanned_msg_id IS NOT NULL AND last_scanned_ingest_seq = 0
            """
        )
        conn.execute(
            """
            UPDATE companies
            SET last_analyzed_ingest_seq = COALESCE(
                (
                    SELECT MAX(m.ingest_seq) FROM messages m
                    WHERE m.account_id = companies.account_id
                      AND m.sent_at <= companies.last_analyzed_at
                ),
                0
            )
            WHERE last_analyzed_at IS NOT NULL AND last_analyzed_ingest_seq = 0
            """
        )
    co_rows = conn.execute("SELECT account_id, company_id FROM companies").fetchall()
    use_fast_bulk = len(co_rows) > 30
    for r in co_rows:
        bootstrap_company_memory_doc(conn, str(r["account_id"]), str(r["company_id"]), mine_history=not use_fast_bulk)


def _migrate_v42_business_agent_and_lifecycle(conn: sqlite3.Connection) -> None:
    """Schema 42: Add structured deal blocker, followup_mode, next_review_at, silence_chase_count,
    pending_agent_trigger, and last_operator_event_at on companies, plus due_snoozed_by_user on company_todos.
    Backfill existing companies cleanly without firing LLM storms on historical idle accounts.
    """
    co_cols = {r[1] for r in conn.execute("PRAGMA table_info(companies)").fetchall()}
    for col_name, col_def in (
        ("blocker_type", "TEXT NOT NULL DEFAULT ''"),
        ("blocker_note", "TEXT NOT NULL DEFAULT ''"),
        ("followup_mode", "TEXT NOT NULL DEFAULT 'active'"),
        ("next_review_at", "TEXT DEFAULT NULL"),
        ("silence_chase_count", "INTEGER NOT NULL DEFAULT 0"),
        ("pending_agent_trigger", "TEXT NOT NULL DEFAULT ''"),
        ("last_operator_event_at", "TEXT DEFAULT NULL"),
    ):
        if col_name not in co_cols:
            conn.execute(f"ALTER TABLE companies ADD COLUMN {col_name} {col_def}")

    td_cols = {r[1] for r in conn.execute("PRAGMA table_info(company_todos)").fetchall()}
    if "due_snoozed_by_user" not in td_cols:
        conn.execute(
            "ALTER TABLE company_todos ADD COLUMN due_snoozed_by_user INTEGER NOT NULL DEFAULT 0"
        )

    # Backfill followup_mode deterministically:
    # 1) Paused ('暂缓') -> 'dormant'
    conn.execute("UPDATE companies SET followup_mode = 'dormant' WHERE stage = '暂缓'")
    # 2) Ordered ('已下单') without open business todos -> 'dormant'; with open business todos -> 'active'
    conn.execute(
        """
        UPDATE companies
        SET followup_mode = CASE
            WHEN EXISTS (
                SELECT 1 FROM company_todos t
                WHERE t.account_id = companies.account_id
                  AND t.company_id = companies.company_id
                  AND t.status = 'open'
                  AND t.kind != 'campaign'
            ) THEN 'active'
            ELSE 'dormant'
        END
        WHERE stage = '已下单'
        """
    )
    # 3) Unconverted ('新建联', '需求沟通', '报价促单'): active iff open non-campaign business todo exists, else 'price_card_pool'
    conn.execute(
        """
        UPDATE companies
        SET followup_mode = CASE
            WHEN EXISTS (
                SELECT 1 FROM company_todos t
                WHERE t.account_id = companies.account_id
                  AND t.company_id = companies.company_id
                  AND t.status = 'open'
                  AND t.kind NOT IN ('campaign', 'icebreak')
            ) THEN 'active'
            ELSE 'price_card_pool'
        END
        WHERE stage IN ('新建联', '需求沟通', '报价促单')
        """
    )


def _migrate_v41_structured_cargo_profile(conn: sqlite3.Connection) -> None:
    """Schema 41: Add standardized 5-field cargo profile columns + field lock JSON on companies,
    deterministically backfill from active shipments/shop routes/rolling_memory, and strip filler text.
    """
    from ..v2.companies_service import (
        clean_rolling_memory_text,
        extract_structured_cargo_from_text,
    )

    existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(companies)").fetchall()}
    for col_name, default_sql in (
        ("target_markets", "''"),
        ("preferred_channels", "''"),
        ("cargo_category", "''"),
        ("typical_volume", "''"),
        ("latest_quote_summary", "''"),
        ("cargo_locks_json", "'{}'"),
    ):
        if col_name not in existing_cols:
            conn.execute(
                f"ALTER TABLE companies ADD COLUMN {col_name} TEXT NOT NULL DEFAULT {default_sql}"
            )

    rows = conn.execute(
        "SELECT account_id, company_id, rolling_memory FROM companies"
    ).fetchall()
    for r in rows:
        acc_id = str(r["account_id"])
        co_id = str(r["company_id"])
        raw_mem = str(r["rolling_memory"] or "")
        cleaned_mem = clean_rolling_memory_text(raw_mem, 400)

        sh = conn.execute(
            """
            SELECT channel, cargo_summary, target_warehouse, quote_note
            FROM company_shipments
            WHERE account_id = ? AND company_id = ? AND status != 'cancelled'
            ORDER BY event_date DESC, created_at DESC
            LIMIT 1
            """,
            (acc_id, co_id),
        ).fetchone()
        routes = [
            str(sr["route_note"] or "").strip()
            for sr in conn.execute(
                "SELECT route_note FROM company_shops WHERE account_id = ? AND company_id = ? ORDER BY created_at ASC",
                (acc_id, co_id),
            ).fetchall()
            if str(sr["route_note"] or "").strip()
        ]

        extracted = extract_structured_cargo_from_text(
            cleaned_mem,
            ship_warehouse=str(sh["target_warehouse"] or "") if sh else "",
            ship_channel=str(sh["channel"] or "") if sh else "",
            ship_cargo=str(sh["cargo_summary"] or "") if sh else "",
            ship_quote=str(sh["quote_note"] or "") if sh else "",
            route_notes=routes,
        )
        conn.execute(
            """
            UPDATE companies
            SET rolling_memory = ?,
                target_markets = ?,
                preferred_channels = ?,
                cargo_category = ?,
                typical_volume = ?,
                latest_quote_summary = ?
            WHERE account_id = ? AND company_id = ?
            """,
            (
                cleaned_mem,
                extracted["target_markets"],
                extracted["preferred_channels"],
                extracted["cargo_category"],
                extracted["typical_volume"],
                extracted["latest_quote_summary"],
                acc_id,
                co_id,
            ),
        )


def _migrate_v40_effective_comm_and_company_cleanup(conn: sqlite3.Connection) -> None:
    """Schema 40 reconciliation:
    1) Unbind non-merchant or inactive contacts leaked into company_contacts (e.g. from 038 mc.contact_id backfill).
    2) Scheme-A cleanup: downgrade unlocked role_source='rule' auto-admitted contacts who have zero substantive
       messages (0 messages or only friend-verify/greeting/emoji noise) and zero shops/shipments/manual notes,
       removing their empty shell bindings.
    3) Delete all companies whose remaining bound merchant contact count is 0 (unless purely manual pre-created
       with primary_contact_id IS NULL and manual shops/shipments), and reconcile primary_contact_id.
    """
    from ..v2.effective_comm import collect_effective_communications

    # 1. Remove non-merchant / inactive bindings from company_contacts
    conn.execute(
        """
        DELETE FROM company_contacts
        WHERE NOT EXISTS (
            SELECT 1 FROM contacts c
            WHERE c.account_id = company_contacts.account_id
              AND c.contact_id = company_contacts.contact_id
              AND c.is_self = 0
              AND c.identity_state = 'active'
              AND c.role = 'merchant'
        )
        """
    )

    # 2. Scheme-A cleanup of historical unlocked role_source='rule' greeting/friend-verify shells
    accounts = [str(r[0]) for r in conn.execute("SELECT account_id FROM accounts").fetchall()]
    for acc_id in accounts:
        eff_profiles = collect_effective_communications(conn, acc_id)
        rule_merchants = conn.execute(
            """
            SELECT c.contact_id, COALESCE(trim(c.contact_note), '') AS contact_note
            FROM contacts c
            WHERE c.account_id = ?
              AND c.is_self = 0
              AND c.identity_state = 'active'
              AND c.role = 'merchant'
              AND COALESCE(c.role_locked, 0) = 0
              AND COALESCE(c.role_source, '') = 'rule'
            """,
            (acc_id,),
        ).fetchall()

        for rm in rule_merchants:
            cid = str(rm["contact_id"])
            if cid in eff_profiles or rm["contact_note"]:
                continue
            bound = conn.execute(
                "SELECT company_id FROM company_contacts WHERE account_id = ? AND contact_id = ?",
                (acc_id, cid),
            ).fetchone()
            if bound is not None:
                co_id = str(bound["company_id"])
                co_row = conn.execute(
                    """
                    SELECT COALESCE(trim(manual_note), '') AS manual_note,
                           COALESCE(name_confirmed, 0) AS name_confirmed,
                           COALESCE(stage_locked, 0) AS stage_locked,
                           COALESCE(trim(rolling_memory), '') AS rolling_memory
                    FROM companies
                    WHERE account_id = ? AND company_id = ?
                    """,
                    (acc_id, co_id),
                ).fetchone()
                co_contact_cnt = conn.execute(
                    "SELECT COUNT(*) FROM company_contacts WHERE account_id = ? AND company_id = ?",
                    (acc_id, co_id),
                ).fetchone()[0]
                has_protected_assets = (
                    bool(
                        co_row
                        and (
                            co_row["manual_note"]
                            or co_row["name_confirmed"]
                            or co_row["stage_locked"]
                        )
                    )
                    or co_contact_cnt > 1
                    or conn.execute(
                        "SELECT 1 FROM company_shops WHERE account_id = ? AND company_id = ? LIMIT 1",
                        (acc_id, co_id),
                    ).fetchone()
                    is not None
                    or conn.execute(
                        "SELECT 1 FROM company_shipments WHERE account_id = ? AND company_id = ? LIMIT 1",
                        (acc_id, co_id),
                    ).fetchone()
                    is not None
                    or conn.execute(
                        "SELECT 1 FROM company_todos WHERE account_id = ? AND company_id = ? AND source = 'manual' LIMIT 1",
                        (acc_id, co_id),
                    ).fetchone()
                    is not None
                    or conn.execute(
                        "SELECT 1 FROM company_logs WHERE account_id = ? AND company_id = ? LIMIT 1",
                        (acc_id, co_id),
                    ).fetchone()
                    is not None
                )
                if has_protected_assets:
                    continue
                conn.execute(
                    "DELETE FROM company_contacts WHERE account_id = ? AND contact_id = ?",
                    (acc_id, cid),
                )

            conn.execute(
                """
                UPDATE contacts
                SET role = 'unknown',
                    role_source = 'unknown',
                    role_reason = '',
                    role_classified_at = NULL,
                    role_version = role_version + 1
                WHERE account_id = ? AND contact_id = ?
                """,
                (acc_id, cid),
            )
            conn.execute(
                "DELETE FROM merchant_todos WHERE account_id = ? AND contact_id = ? AND source = 'ai'",
                (acc_id, cid),
            )
            conn.execute(
                "DELETE FROM merchant_cards WHERE account_id = ? AND contact_id = ? AND COALESCE(trim(manual_note), '') = ''",
                (acc_id, cid),
            )

    # 3. Delete 0-contact orphan ghost companies (where primary_contact_id IS NOT NULL, or empty unconfirmed shells with primary_contact_id IS NULL)
    conn.execute(
        """
        DELETE FROM companies
        WHERE NOT EXISTS (
            SELECT 1 FROM company_contacts cc
            WHERE cc.account_id = companies.account_id
              AND cc.company_id = companies.company_id
        )
        AND (
            companies.primary_contact_id IS NOT NULL
            OR (
                COALESCE(companies.name_confirmed, 0) = 0
                AND trim(COALESCE(companies.manual_note, '')) = ''
                AND NOT EXISTS (
                    SELECT 1 FROM company_shops cs
                    WHERE cs.account_id = companies.account_id
                      AND cs.company_id = companies.company_id
                )
                AND NOT EXISTS (
                    SELECT 1 FROM company_shipments sh
                    WHERE sh.account_id = companies.account_id
                      AND sh.company_id = companies.company_id
                )
                AND NOT EXISTS (
                    SELECT 1 FROM company_todos td
                    WHERE td.account_id = companies.account_id
                      AND td.company_id = companies.company_id
                      AND td.source = 'manual'
                )
                AND NOT EXISTS (
                    SELECT 1 FROM company_logs lg
                    WHERE lg.account_id = companies.account_id
                      AND lg.company_id = companies.company_id
                )
            )
        )
        """
    )

    # 4. Reconcile primary_contact_id on remaining companies so it always points to a valid bound contact
    conn.execute(
        """
        UPDATE companies
        SET primary_contact_id = (
            SELECT cc.contact_id
            FROM company_contacts cc
            WHERE cc.account_id = companies.account_id
              AND cc.company_id = companies.company_id
            ORDER BY cc.created_at ASC, cc.contact_id ASC
            LIMIT 1
        )
        WHERE EXISTS (
            SELECT 1 FROM company_contacts cc
            WHERE cc.account_id = companies.account_id
              AND cc.company_id = companies.company_id
        )
        AND (
            primary_contact_id IS NULL
            OR NOT EXISTS (
                SELECT 1 FROM company_contacts cc2
                WHERE cc2.account_id = companies.account_id
                  AND cc2.company_id = companies.company_id
                  AND cc2.contact_id = companies.primary_contact_id
            )
        )
        """
    )



def _migrate_v45_batch_provider_and_history_init(conn: sqlite3.Connection) -> None:
    ship_cols = {r[1] for r in conn.execute("PRAGMA table_info(company_shipments)").fetchall()}
    if ship_cols and "provider_name" not in ship_cols:
        conn.execute("ALTER TABLE company_shipments ADD COLUMN provider_name TEXT NOT NULL DEFAULT ''")

    co_cols = {r[1] for r in conn.execute("PRAGMA table_info(companies)").fetchall()}
    if co_cols:
        if "history_initialized" not in co_cols:
            conn.execute("ALTER TABLE companies ADD COLUMN history_initialized INTEGER NOT NULL DEFAULT 0")
        if "history_min_msg_ts" not in co_cols:
            conn.execute("ALTER TABLE companies ADD COLUMN history_min_msg_ts TEXT NOT NULL DEFAULT ''")
        if "suspected_role" not in co_cols:
            conn.execute("ALTER TABLE companies ADD COLUMN suspected_role TEXT NOT NULL DEFAULT ''")
        if "suspected_role_reason" not in co_cols:
            conn.execute("ALTER TABLE companies ADD COLUMN suspected_role_reason TEXT NOT NULL DEFAULT ''")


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
    (39, "038_company_bento_workspace.sql"),
    (40, _migrate_v40_effective_comm_and_company_cleanup),
    (41, _migrate_v41_structured_cargo_profile),
    (42, _migrate_v42_business_agent_and_lifecycle),
    (43, _migrate_v43_cloud_multi_region_and_memory_ledger),
    (44, "044_cloud_self_bind_and_provenance.sql"),
    (45, _migrate_v45_batch_provider_and_history_init),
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
