"""Background 60-minute single-flight AutoPipelineCoordinator with Start/Pause toggle and zero-window-leak dirty detection."""
from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import sqlite3
import time
from typing import Callable
import uuid

from ..accounts import AccountError, selected_account
from ..contacts.classifier import classify_unknown_contacts_short_conn
from ..contacts.scope import decisions as scope_decisions
from ..model.contracts import ModelCallError
from ..model.credentials import CredentialStore
from ..model.settings import read_saved
from ..operations.contracts import OperationScope
from ..operations.service import OperationError, control_operation, create_operation, get_operation
from ..source.adapter import SourceError
from ..source.contracts import ContactKey
from ..storage.db import open_existing_db
from .auto_patrol import admit_private_contacts, run_preshipment_patrol, seed_new_merchant_icebreaks
from .company_links import load_company_link_maps
from .context_loader import batch_merchant_signals
from .shipment_scanner import backfill_merchant_shipments
from .summarizer import CURRENT_ANALYSIS_VERSION, refresh_merchant_card_short_conn

logger = logging.getLogger(__name__)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def find_dirty_merchants(conn: sqlite3.Connection, account_id: str) -> list[str]:
    """找出所有有消息且（有新消息未分析 或 analysis_version < CURRENT_ANALYSIS_VERSION）的活跃商家。"""
    rows = conn.execute(
        """
        SELECT c.contact_id, mc.stage, mc.stage_locked,
               mc.last_analyzed_msg_id, mc.last_analyzed_at,
               COALESCE(mc.analysis_version, 0) AS analysis_version
        FROM contacts c
        LEFT JOIN merchant_cards mc
          ON mc.account_id = c.account_id AND mc.contact_id = c.contact_id
        WHERE c.account_id = ?
          AND c.is_self = 0
          AND c.identity_state = 'active'
          AND c.role = 'merchant'
        """,
        (account_id,),
    ).fetchall()
    if not rows:
        return []

    member_to_primary, _ = load_company_link_maps(conn, account_id)
    decisions = scope_decisions(conn, account_id, contact_ids={r["contact_id"] for r in rows})
    included = [
        r
        for r in rows
        if r["contact_id"] not in member_to_primary
        and decisions[r["contact_id"]].included
        and r["stage"] not in {"暂缓", "无效"}
    ]
    if not included:
        return []

    signals = batch_merchant_signals(conn, account_id, {r["contact_id"] for r in included})
    dirty: list[tuple[str, str]] = []
    for r in included:
        cid = r["contact_id"]
        sig = signals.get(cid)
        if not sig or not sig.last_message_at:
            continue
        last_at = r["last_analyzed_at"]
        last_mid = r["last_analyzed_msg_id"]
        ver = int(r["analysis_version"] or 0)
        if not last_at or not last_mid or sig.last_message_at > last_at or ver < CURRENT_ANALYSIS_VERSION:
            dirty.append((sig.last_message_at, cid))

    dirty.sort(key=lambda item: item[0], reverse=True)
    return [cid for _, cid in dirty]


class AutoPipelineCoordinator:
    """Single-flight background coordinator with persistent Start/Pause control."""

    def __init__(
        self,
        *,
        database_path: Path,
        settings,
        services,
        worker_getter: Callable[[], object | None],
        interval_seconds: float = 3600.0,
        min_tick_gap_seconds: float = 300.0,
    ) -> None:
        self.database_path = database_path
        self.settings = settings
        self.services = services
        self.worker_getter = worker_getter
        self.interval_seconds = interval_seconds
        self.min_tick_gap_seconds = min_tick_gap_seconds

        self._lock = asyncio.Lock()
        self._closed = False
        self._loop_task: asyncio.Task | None = None
        self._active_cycle_task: asyncio.Task | None = None

        self._enabled_cache: dict[str, bool] = {}
        self._running = False
        self._phase = "idle"
        self._remaining_cards = 0
        self._completed_seq = 0
        self._last_completed_at: str | None = None
        self._last_completed_mono: float = 0.0
        self._last_note = ""
        self._last_summary: dict[str, int] = {
            "private_admitted": 0,
            "orders_inserted": 0,
            "roles_updated": 0,
            "cards_refreshed": 0,
            "patrol_todos": 0,
        }

    def is_enabled(self, account_id: str | None = None) -> bool:
        if not account_id:
            if self._enabled_cache:
                return next(iter(self._enabled_cache.values()))
            return True
        if account_id in self._enabled_cache:
            return self._enabled_cache[account_id]
        enabled = True
        try:
            with closing(open_existing_db(self.database_path, readonly=True)) as conn, conn:
                conn.execute("BEGIN")
                row = conn.execute(
                    "SELECT value_json FROM settings WHERE account_id=? AND name='auto_pipeline'",
                    (account_id,),
                ).fetchone()
                if row and row[0]:
                    data = json.loads(row[0])
                    if isinstance(data, dict) and isinstance(data.get("enabled"), bool):
                        enabled = data["enabled"]
        except Exception:
            enabled = True
        self._enabled_cache[account_id] = enabled
        return enabled

    def _progress_text(self, enabled: bool) -> str:
        if not enabled:
            return "已暂停"
        if not self._running:
            return ""
        if self._phase == "sync":
            return "正在同步微信消息…"
        if self._phase == "patrol":
            return "正在扫描单号与待办线索…"
        if self._phase == "classify":
            return "正在识别新发言联系人…"
        if self._phase == "refresh_cards":
            if self._remaining_cards > 0:
                return f"正在整理待办（余 {self._remaining_cards} 位）…"
            return "正在整理待办…"
        return "自动整理中…"

    def status_snapshot(self, account_id: str | None = None) -> dict:
        enabled = self.is_enabled(account_id)
        return {
            "enabled": enabled,
            "running": self._running,
            "phase": self._phase,
            "progress_text": self._progress_text(enabled),
            "completed_seq": self._completed_seq,
            "last_completed_at": self._last_completed_at,
            "last_note": self._last_note,
            "last_summary": dict(self._last_summary),
        }

    async def set_enabled(self, account_id: str, enabled: bool) -> dict:
        self._enabled_cache[account_id] = enabled
        try:
            with closing(open_existing_db(self.database_path)) as conn:
                conn.execute(
                    """
                    INSERT INTO settings(account_id, name, value_json, version)
                    VALUES (?, 'auto_pipeline', ?, 1)
                    ON CONFLICT(account_id, name) DO UPDATE SET
                        value_json = excluded.value_json,
                        version = settings.version + 1
                    """,
                    (account_id, json.dumps({"enabled": enabled})),
                )
                if not enabled:
                    # Also stop any queued/running sync operation immediately
                    active_ops = conn.execute(
                        "SELECT id FROM operations WHERE account_id=? AND state IN ('queued', 'running')",
                        (account_id,),
                    ).fetchall()
                    worker = self.worker_getter()
                    for row in active_ops:
                        try:
                            res = control_operation(conn, account_id, row["id"], "stop")
                            if worker is not None:
                                stop_fn = getattr(worker, "stop_operation", None)
                                if callable(stop_fn):
                                    stop_fn(res.id)
                        except Exception:
                            pass
                conn.commit()
        except Exception:
            logger.debug("set_enabled persistence error", exc_info=True)

        if not enabled:
            if self._active_cycle_task is not None and not self._active_cycle_task.done():
                self._active_cycle_task.cancel()
                try:
                    await self._active_cycle_task
                except (asyncio.CancelledError, Exception):
                    pass
            self._running = False
            self._phase = "idle"
            self._remaining_cards = 0
            return self.status_snapshot(account_id)

        return self.trigger_tick(account_id, force=True)

    def start(self) -> None:
        if self._loop_task is None:
            self._loop_task = asyncio.create_task(self._periodic_loop())

    async def close(self) -> None:
        self._closed = True
        if self._active_cycle_task is not None and not self._active_cycle_task.done():
            self._active_cycle_task.cancel()
            try:
                await self._active_cycle_task
            except (asyncio.CancelledError, Exception):
                pass
        if self._loop_task is not None and not self._loop_task.done():
            self._loop_task.cancel()
            try:
                await self._loop_task
            except (asyncio.CancelledError, Exception):
                pass

    def trigger_tick(self, account_id: str, *, force: bool = False) -> dict:
        if self._closed or self._running or self._lock.locked():
            return self.status_snapshot(account_id)
        if not self.is_enabled(account_id):
            return self.status_snapshot(account_id)
        now_m = time.monotonic()
        if (
            not force
            and self._last_completed_mono > 0
            and (now_m - self._last_completed_mono) < self.min_tick_gap_seconds
        ):
            return self.status_snapshot(account_id)
        self._active_cycle_task = asyncio.create_task(self.run_cycle(account_id))
        snap = self.status_snapshot(account_id)
        snap["running"] = True
        snap["phase"] = "sync"
        snap["progress_text"] = "正在同步微信消息…"
        return snap

    async def _periodic_loop(self) -> None:
        try:
            await asyncio.sleep(1.5)
        except asyncio.CancelledError:
            return
        while not self._closed:
            try:
                account_id = None
                with closing(open_existing_db(self.database_path, readonly=True)) as conn, conn:
                    conn.execute("BEGIN")
                    account_id = selected_account(conn, self.settings, self.services)
                if account_id and self.is_enabled(account_id):
                    await self.run_cycle(account_id)
            except AccountError:
                pass
            except asyncio.CancelledError:
                return
            except Exception:
                logger.debug("periodic auto-pipeline skipped", exc_info=True)

            try:
                await asyncio.sleep(self.interval_seconds)
            except asyncio.CancelledError:
                return

    async def _try_local_wechat_sync(self, account_id: str) -> str:
        if not self.is_enabled(account_id):
            return "paused"
        worker = self.worker_getter()
        if worker is None:
            return "worker_inactive"
        op_id: str | None = None
        try:
            with closing(open_existing_db(self.database_path)) as conn:
                active_row = conn.execute(
                    """
                    SELECT id FROM operations
                    WHERE account_id = ? AND state IN ('queued', 'running', 'stop_requested')
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (account_id,),
                ).fetchone()
                if active_row:
                    op_id = active_row[0]
                else:
                    op = create_operation(
                        conn,
                        "sync",
                        OperationScope(account_id=account_id),
                        f"auto-sync-{uuid.uuid4()}",
                    )
                    op_id = op.id
            wake = getattr(worker, "wake", None)
            if wake is not None:
                wake.set()
        except (OperationError, SourceError, AccountError, sqlite3.Error) as exc:
            return f"sync_skipped:{exc}"

        if not op_id:
            return "sync_noop"

        deadline = time.monotonic() + 180.0
        while not self._closed and self.is_enabled(account_id) and time.monotonic() < deadline:
            try:
                with closing(open_existing_db(self.database_path, readonly=True)) as conn, conn:
                    conn.execute("BEGIN")
                    cur_op = get_operation(conn, account_id, op_id, include_items=False)
                if cur_op.state not in {"queued", "running", "stop_requested"}:
                    return f"sync_{cur_op.state}"
            except Exception:
                return "sync_poll_ended"
            await asyncio.sleep(0.5)
        return "sync_timeout_continued"

    async def run_cycle(self, account_id: str) -> dict:
        if self._closed or not self.is_enabled(account_id):
            return self.status_snapshot(account_id)
        async with self._lock:
            if not self.is_enabled(account_id):
                return self.status_snapshot(account_id)
            self._running = True
            self._phase = "sync"
            self._remaining_cards = 0
            summary = {
                "private_admitted": 0,
                "orders_inserted": 0,
                "roles_updated": 0,
                "cards_refreshed": 0,
                "patrol_todos": 0,
            }
            note_parts: list[str] = []
            try:
                sync_note = await self._try_local_wechat_sync(account_id)
                note_parts.append(sync_note)
                if not self.is_enabled(account_id):
                    return self.status_snapshot(account_id)

                # Step 2: 0-Token deterministic pass
                self._phase = "patrol"
                model_ready = False
                with closing(open_existing_db(self.database_path)) as conn:
                    adm = admit_private_contacts(conn, account_id)
                    bf = backfill_merchant_shipments(conn, account_id)
                    pt = run_preshipment_patrol(conn, account_id)
                    saved_model, _ = read_saved(conn, account_id)
                    model_ready = bool(saved_model)

                summary["private_admitted"] += adm["admitted"]
                summary["orders_inserted"] += bf["orders_inserted"]
                summary["patrol_todos"] += pt["intent_todos_created"] + pt["provider_timeout_todos_created"]

                # Step 3: AI role classification (speakers only) + dirty merchant refresh
                if model_ready and not self._closed and self.is_enabled(account_id):
                    self._phase = "classify"
                    creds = (
                        getattr(self.services, "credentials", None)
                        or getattr(self.services, "credential_store", None)
                        or CredentialStore()
                    )
                    new_merchant_ids: list[str] = []
                    for _ in range(10):
                        if self._closed or not self.is_enabled(account_id):
                            break
                        c_res = await classify_unknown_contacts_short_conn(
                            self.database_path,
                            account_id,
                            creds,
                            limit=100,
                            require_direct_communication=True,
                        )
                        added_roles = c_res["rule_updated"] + c_res["ai_updated"]
                        summary["roles_updated"] += added_roles
                        new_merchant_ids.extend(c_res.get("new_merchant_ids") or [])
                        if c_res["remaining"] == 0 or c_res["scanned"] == 0 or c_res["failed_batches"] > 0:
                            break

                    if summary["roles_updated"] > 0 and self.is_enabled(account_id):
                        with closing(open_existing_db(self.database_path)) as conn:
                            bf2 = backfill_merchant_shipments(conn, account_id)
                            summary["orders_inserted"] += bf2["orders_inserted"]

                    self._phase = "refresh_cards"
                    with closing(open_existing_db(self.database_path, readonly=True)) as conn, conn:
                        conn.execute("BEGIN")
                        dirty_ids = find_dirty_merchants(conn, account_id)

                    self._remaining_cards = len(dirty_ids)
                    sem = asyncio.Semaphore(3)
                    chunk_size = 20
                    for i in range(0, len(dirty_ids), chunk_size):
                        if self._closed or not self.is_enabled(account_id):
                            break
                        chunk = dirty_ids[i : i + chunk_size]
                        chunk_ok = 0

                        async def _refresh_one(cid: str) -> None:
                            nonlocal chunk_ok
                            if not self.is_enabled(account_id):
                                return
                            async with sem:
                                if not self.is_enabled(account_id):
                                    return
                                try:
                                    await refresh_merchant_card_short_conn(
                                        self.database_path,
                                        ContactKey(account_id=account_id, contact_id=cid),
                                        creds,
                                        force=False,
                                    )
                                    chunk_ok += 1
                                except ModelCallError as exc:
                                    logger.debug("auto-pipeline card refresh skipped (%s): %s", cid, exc)
                                except Exception:
                                    logger.debug("auto-pipeline card refresh error (%s)", cid, exc_info=True)
                                finally:
                                    self._remaining_cards = max(0, self._remaining_cards - 1)

                        await asyncio.gather(*(_refresh_one(cid) for cid in chunk))
                        summary["cards_refreshed"] += chunk_ok
                        if chunk_ok > 0 and (i + chunk_size) < len(dirty_ids):
                            self._completed_seq += 1

                    if self.is_enabled(account_id):
                        with closing(open_existing_db(self.database_path)) as conn:
                            seeded = seed_new_merchant_icebreaks(conn, account_id, new_merchant_ids)
                            pt2 = run_preshipment_patrol(conn, account_id)
                            summary["patrol_todos"] += (
                                seeded["seeded"]
                                + pt2["intent_todos_created"]
                                + pt2["provider_timeout_todos_created"]
                            )

                self._last_summary = summary
                self._last_completed_at = _utc_now_iso()
                self._last_completed_mono = time.monotonic()
                self._last_note = ",".join(note_parts)
                self._completed_seq += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("auto-pipeline cycle error", exc_info=True)
                self._last_note = f"cycle_skipped:{exc}"
            finally:
                self._running = False
                self._phase = "idle"
                self._remaining_cards = 0

            return self.status_snapshot(account_id)
