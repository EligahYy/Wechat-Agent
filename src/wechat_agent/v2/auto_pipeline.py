"""Background configurable single-flight AutoPipelineCoordinator with Start/Pause, interval floor, and manual cooldown."""
from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime, timezone
import json
import logging
import math
from pathlib import Path
import sqlite3
import time
from typing import Callable
import uuid

from ..accounts import AccountError, selected_account
from ..contacts.scope import decisions as scope_decisions
from ..model.credentials import CredentialStore
from ..model.settings import read_saved
from ..operations.contracts import OperationScope
from ..operations.service import OperationError, control_operation, create_operation, get_operation
from ..source.adapter import SourceError
from ..storage.db import open_existing_db
from .auto_patrol import admit_private_contacts, run_preshipment_patrol
from .company_links import load_company_link_maps
from .context_loader import batch_merchant_signals
from .shipment_scanner import backfill_merchant_shipments
from .business_agent import run_company_business_agent
from .rolling_engine import (
    MAX_AGENT_CONCURRENCY,
    _make_default_llm_caller,
    clear_company_agent_failure,
    is_company_in_failure_cooldown,
    record_company_agent_failure,
    run_company_rolling_pipeline_short_conn,
    seed_offline_company_signals,
    select_prioritized_agent_queue,
)
from .summarizer import _load_model_request_config
from .summarizer import CURRENT_ANALYSIS_VERSION

logger = logging.getLogger(__name__)

MIN_AUTO_INTERVAL_MINUTES = 5
MAX_AUTO_INTERVAL_MINUTES = 1440
DEFAULT_AUTO_INTERVAL_MINUTES = 60
MIN_MANUAL_SYNC_GAP_SECONDS = 30.0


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
        and r["stage"] != "暂缓"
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
    """Single-flight background coordinator with persistent Start/Pause, interval floor (5m), and manual cooldown (30s)."""

    def __init__(
        self,
        *,
        database_path: Path,
        settings,
        services,
        worker_getter: Callable[[], object | None],
        interval_seconds: float = 3600.0,
        min_tick_gap_seconds: float = 300.0,
        min_manual_gap_seconds: float = MIN_MANUAL_SYNC_GAP_SECONDS,
    ) -> None:
        self.database_path = database_path
        self.settings = settings
        self.services = services
        self.worker_getter = worker_getter
        self.interval_seconds = interval_seconds
        self.min_tick_gap_seconds = min_tick_gap_seconds
        self.min_manual_gap_seconds = min_manual_gap_seconds

        self._lock = asyncio.Lock()
        self._loop_wake = asyncio.Event()
        self._closed = False
        self._cancel_requested = False
        self._loop_task: asyncio.Task | None = None
        self._active_cycle_task: asyncio.Task | None = None
        self._queued_manual_account: str | None = None
        self._push_wakeup_tasks: dict[str, asyncio.Task] = {}

        self._enabled_cache: dict[str, bool] = {}
        self._interval_cache: dict[str, int] = {}
        self._running = False
        self._phase = "idle"
        self._remaining_cards = 0
        self._completed_seq = 0
        self._last_completed_at: str | None = None
        self._last_completed_mono: float = 0.0
        self._last_manual_trigger_mono: float = 0.0
        self._last_note = ""
        self._last_summary: dict[str, int] = {
            "private_admitted": 0,
            "orders_inserted": 0,
            "roles_updated": 0,
            "cards_refreshed": 0,
            "patrol_todos": 0,
        }

    def _default_interval_minutes(self) -> int:
        raw = int(round(self.interval_seconds / 60.0))
        return max(MIN_AUTO_INTERVAL_MINUTES, min(MAX_AUTO_INTERVAL_MINUTES, raw or DEFAULT_AUTO_INTERVAL_MINUTES))

    def _ensure_loaded(self, account_id: str) -> tuple[bool, int]:
        if account_id in self._enabled_cache and account_id in self._interval_cache:
            return self._enabled_cache[account_id], self._interval_cache[account_id]
        enabled = True
        interval_min = self._default_interval_minutes()
        try:
            with closing(open_existing_db(self.database_path, readonly=True)) as conn, conn:
                conn.execute("BEGIN")
                row = conn.execute(
                    "SELECT value_json FROM settings WHERE account_id=? AND name='auto_pipeline'",
                    (account_id,),
                ).fetchone()
                if row and row[0]:
                    data = json.loads(row[0])
                    if isinstance(data, dict):
                        if isinstance(data.get("enabled"), bool):
                            enabled = data["enabled"]
                        raw_int = data.get("interval_minutes")
                        if type(raw_int) is int:
                            interval_min = max(MIN_AUTO_INTERVAL_MINUTES, min(MAX_AUTO_INTERVAL_MINUTES, raw_int))
        except Exception:
            pass
        self._enabled_cache[account_id] = enabled
        self._interval_cache[account_id] = interval_min
        return enabled, interval_min

    def is_enabled(self, account_id: str | None = None) -> bool:
        if not account_id:
            if self._enabled_cache:
                return next(iter(self._enabled_cache.values()))
            return True
        return self._ensure_loaded(account_id)[0]

    def get_interval_minutes(self, account_id: str | None = None) -> int:
        if not account_id:
            if self._interval_cache:
                return next(iter(self._interval_cache.values()))
            return self._default_interval_minutes()
        return self._ensure_loaded(account_id)[1]

    def manual_cooldown_remaining(self) -> int:
        if self._last_manual_trigger_mono <= 0:
            return 0
        elapsed = time.monotonic() - self._last_manual_trigger_mono
        if elapsed >= self.min_manual_gap_seconds:
            return 0
        return max(1, int(math.ceil(self.min_manual_gap_seconds - elapsed)))

    def _should_continue(self, account_id: str, *, manual: bool) -> bool:
        if self._closed or self._cancel_requested:
            return False
        if manual:
            return True
        return self.is_enabled(account_id)

    def _progress_text(self, enabled: bool) -> str:
        if self._running:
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
        if not enabled:
            return "已暂停"
        return ""

    def status_snapshot(self, account_id: str | None = None) -> dict:
        enabled = self.is_enabled(account_id)
        interval_minutes = self.get_interval_minutes(account_id)
        return {
            "enabled": enabled,
            "interval_minutes": interval_minutes,
            "min_interval_minutes": MIN_AUTO_INTERVAL_MINUTES,
            "manual_cooldown_seconds": int(self.min_manual_gap_seconds),
            "manual_cooldown_remaining_seconds": self.manual_cooldown_remaining(),
            "throttled": False,
            "running": self._running,
            "phase": self._phase,
            "progress_text": self._progress_text(enabled),
            "completed_seq": self._completed_seq,
            "last_completed_at": self._last_completed_at,
            "last_note": self._last_note,
            "last_summary": dict(self._last_summary),
        }

    async def set_config(
        self,
        account_id: str,
        *,
        enabled: bool | None = None,
        interval_minutes: int | None = None,
    ) -> dict:
        if interval_minutes is not None:
            if type(interval_minutes) is not int or not (
                MIN_AUTO_INTERVAL_MINUTES <= interval_minutes <= MAX_AUTO_INTERVAL_MINUTES
            ):
                raise ValueError("interval_minutes_out_of_range")

        prev_enabled, prev_interval = self._ensure_loaded(account_id)
        next_enabled = prev_enabled if enabled is None else bool(enabled)
        next_interval = prev_interval if interval_minutes is None else int(interval_minutes)

        self._enabled_cache[account_id] = next_enabled
        self._interval_cache[account_id] = next_interval
        self.interval_seconds = float(next_interval * 60)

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
                    (
                        account_id,
                        json.dumps({"enabled": next_enabled, "interval_minutes": next_interval}),
                    ),
                )
                if enabled is False:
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
            logger.debug("set_config persistence error", exc_info=True)

        self._loop_wake.set()

        if enabled is False:
            self._cancel_requested = True
            self._queued_manual_account = None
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

        if enabled is True and not prev_enabled:
            return self.trigger_tick(account_id, force=True)

        return self.status_snapshot(account_id)

    async def set_enabled(self, account_id: str, enabled: bool) -> dict:
        return await self.set_config(account_id, enabled=enabled)

    def start(self) -> None:
        try:
            self._event_loop = asyncio.get_running_loop()
        except RuntimeError:
            self._event_loop = None
        if self._loop_task is None:
            self._loop_task = asyncio.create_task(self._periodic_loop())

    async def close(self) -> None:
        self._closed = True
        self._cancel_requested = True
        for _wt in list(self._push_wakeup_tasks.values()):
            _wt.cancel()
        self._push_wakeup_tasks.clear()
        self._queued_manual_account = None
        self._loop_wake.set()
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

    def schedule_debounced_push_wakeup(self, account_id: str, *, delay_seconds: float = 12.0) -> None:
        if self._closed or not self.is_enabled(account_id):
            return
        prev_t = self._push_wakeup_tasks.pop(account_id, None)
        if prev_t is not None and not prev_t.done():
            prev_t.cancel()

        async def _delayed_wake() -> None:
            try:
                await asyncio.sleep(max(0.05, float(delay_seconds)))
                if self._closed or self._running or not self.is_enabled(account_id):
                    return
                with closing(open_existing_db(self.database_path, readonly=True)) as conn:
                    saved_model, _ = read_saved(conn, account_id)
                if not saved_model:
                    return
                self.trigger_tick(account_id, force=(self._last_completed_mono <= 0.0), manual=False)
            except asyncio.CancelledError:
                return
            except Exception:
                logger.debug("debounced push wakeup skipped", exc_info=True)

        try:
            loop = asyncio.get_running_loop()
            self._push_wakeup_tasks[account_id] = loop.create_task(_delayed_wake())
        except RuntimeError:
            pass

    def trigger_tick(self, account_id: str, *, force: bool = False, manual: bool = False) -> dict:
        if self._closed:
            return self.status_snapshot(account_id)
        if self._running or self._lock.locked():
            if manual:
                self._queued_manual_account = account_id
                snap = self.status_snapshot(account_id)
                snap["running"] = True
                snap["throttled"] = False
                return snap
            return self.status_snapshot(account_id)
        if manual:
            rem = self.manual_cooldown_remaining()
            if rem > 0:
                snap = self.status_snapshot(account_id)
                snap["throttled"] = True
                snap["manual_cooldown_remaining_seconds"] = rem
                return snap
            self._last_manual_trigger_mono = time.monotonic()
            self._cancel_requested = False
            self._active_cycle_task = asyncio.create_task(self.run_cycle(account_id, manual=True))
            is_cloud = bool(getattr(self.settings, "is_cloud_mode", False))
            snap = self.status_snapshot(account_id)
            snap["running"] = True
            snap["phase"] = "patrol" if is_cloud else "sync"
            snap["progress_text"] = "正在扫描单号与待办线索…" if is_cloud else "正在同步微信消息…"
            snap["throttled"] = False
            return snap

        if not self.is_enabled(account_id):
            return self.status_snapshot(account_id)
        now_m = time.monotonic()
        is_cloud_acc = bool(getattr(self.settings, "is_cloud_mode", False)) or account_id == "cloud_shared"
        configured_gap = float(self.get_interval_minutes(account_id) * 60)
        effective_gap = configured_gap if is_cloud_acc else min(self.min_tick_gap_seconds, configured_gap)
        if (
            not force
            and self._last_completed_mono > 0
            and (now_m - self._last_completed_mono) < effective_gap
        ):
            return self.status_snapshot(account_id)
        is_cloud = bool(getattr(self.settings, "is_cloud_mode", False))
        self._cancel_requested = False
        self._active_cycle_task = asyncio.create_task(self.run_cycle(account_id, manual=False))
        snap = self.status_snapshot(account_id)
        snap["running"] = True
        snap["phase"] = "patrol" if is_cloud else "sync"
        snap["progress_text"] = "正在扫描单号与待办线索…" if is_cloud else "正在同步微信消息…"
        return snap

    async def _periodic_loop(self) -> None:
        try:
            await asyncio.sleep(1.5)
        except asyncio.CancelledError:
            return
        while not self._closed:
            sleep_seconds = self.interval_seconds
            try:
                account_id = None
                with closing(open_existing_db(self.database_path, readonly=True)) as conn, conn:
                    conn.execute("BEGIN")
                    account_id = selected_account(conn, self.settings, self.services)
                if account_id:
                    cfg_seconds = float(self.get_interval_minutes(account_id) * 60)
                    sleep_seconds = cfg_seconds
                    if self.is_enabled(account_id):
                        if self._last_completed_mono <= 0 or (time.monotonic() - self._last_completed_mono) >= cfg_seconds:
                            await self.run_cycle(account_id, manual=False)
                            sleep_seconds = float(self.get_interval_minutes(account_id) * 60)
                        else:
                            sleep_seconds = max(1.0, cfg_seconds - (time.monotonic() - self._last_completed_mono))
            except AccountError:
                pass
            except asyncio.CancelledError:
                return
            except Exception:
                logger.debug("periodic auto-pipeline skipped", exc_info=True)

            self._loop_wake.clear()
            try:
                await asyncio.wait_for(self._loop_wake.wait(), timeout=max(1.0, sleep_seconds))
            except TimeoutError:
                pass
            except asyncio.CancelledError:
                return

    async def _try_local_wechat_sync(self, account_id: str, *, manual: bool = False) -> str:
        if not self._should_continue(account_id, manual=manual):
            return "paused"
        if getattr(self.settings, "is_cloud_mode", False) or account_id == "cloud_shared":
            return "cloud_push_mode"
        worker = self.worker_getter()
        if worker is None:
            return "worker_inactive"

        transient_meta_codes = {"source_metadata_changed", "source_changed_during_sync"}
        last_terminal_state = "noop"

        for attempt in range(2):
            if not self._should_continue(account_id, manual=manual):
                return "paused"
            op_id: str | None = None
            try:
                with closing(open_existing_db(self.database_path)) as conn:
                    active_row = (
                        conn.execute(
                            """
                            SELECT id FROM operations
                            WHERE account_id = ? AND state IN ('queued', 'running', 'stop_requested')
                            ORDER BY created_at DESC LIMIT 1
                            """,
                            (account_id,),
                        ).fetchone()
                        if attempt == 0
                        else None
                    )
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
            should_retry = False
            while self._should_continue(account_id, manual=manual) and time.monotonic() < deadline:
                try:
                    with closing(open_existing_db(self.database_path, readonly=True)) as conn, conn:
                        conn.execute("BEGIN")
                        cur_op = get_operation(conn, account_id, op_id, include_items=True)
                    if cur_op.state not in {"queued", "running", "stop_requested"}:
                        last_terminal_state = cur_op.state
                        if cur_op.state == "failed" and attempt == 0:
                            op_gaps = {
                                gap
                                for item in (cur_op.items or [])
                                for gap in (item.gaps or [])
                            }
                            if cur_op.error_code in transient_meta_codes or bool(
                                op_gaps & transient_meta_codes
                            ):
                                should_retry = True
                                break
                        return f"sync_{cur_op.state}"
                except Exception:
                    return "sync_poll_ended"
                await asyncio.sleep(0.5)

            if not should_retry:
                return "sync_timeout_continued"

        return f"sync_{last_terminal_state}"

    def notify_pending_agent(self, account_id: str) -> None:
        """Schedule a non-sync serialized Business Agent pass for pending operator notes/completions."""
        if self._closed or not self.is_enabled(account_id):
            return
        if self._running or self._lock.locked():
            self._loop_wake.set()
            return
        try:
            loop = asyncio.get_running_loop()
            self._event_loop = loop
            self._cancel_requested = False
            self._active_cycle_task = loop.create_task(self.run_pending_agent_only(account_id))
            return
        except RuntimeError:
            pass
        ev_loop = getattr(self, "_event_loop", None)
        if ev_loop is not None and ev_loop.is_running():
            ev_loop.call_soon_threadsafe(self.notify_pending_agent, account_id)

    async def run_pending_agent_only(self, account_id: str) -> dict:
        if self._closed or not self.is_enabled(account_id):
            return self.status_snapshot(account_id)
        async with self._lock:
            if self._closed or not self.is_enabled(account_id):
                return self.status_snapshot(account_id)
            creds = (
                getattr(self.services, "credentials", None)
                or getattr(self.services, "credential_store", None)
                or CredentialStore()
            )
            caller = None
            pending_items: list[tuple[str, str]] = []
            with closing(open_existing_db(self.database_path, readonly=True)) as conn, conn:
                conn.execute("BEGIN")
                try:
                    cfg = _load_model_request_config(conn, account_id, creds)
                    caller = _make_default_llm_caller(cfg)
                except Exception:
                    caller = None
                if caller is not None:
                    rows = conn.execute(
                        """
                        SELECT company_id, pending_agent_trigger
                        FROM companies
                        WHERE account_id = ?
                          AND COALESCE(pending_agent_trigger, '') != ''
                          AND NOT (stage = '暂缓' AND stage_locked = 1)
                        ORDER BY COALESCE(last_operator_event_at, updated_at) ASC
                        LIMIT 10
                        """,
                        (account_id,),
                    ).fetchall()
                    pending_items = [
                        (str(r["company_id"]), str(r["pending_agent_trigger"]))
                        for r in rows
                        if not is_company_in_failure_cooldown(account_id, str(r["company_id"]))
                    ]
            if caller is not None and pending_items:
                self._running = True
                self._phase = "refresh_cards"
                self._remaining_cards = len(pending_items)
                try:
                    sem = asyncio.Semaphore(MAX_AGENT_CONCURRENCY)

                    async def _run_pending_one(co_id: str, trig: str) -> None:
                        async with sem:
                            if not self._should_continue(account_id, manual=False):
                                return
                            try:
                                res_ag = await run_company_business_agent(
                                    self.database_path, account_id, co_id, llm_caller=caller, trigger=trig
                                )
                                if res_ag.get("reason") != "agent_no_commit":
                                    clear_company_agent_failure(account_id, co_id)
                            except Exception:
                                logger.warning("pending agent company failed (%s)", co_id, exc_info=True)
                                record_company_agent_failure(self.database_path, account_id, co_id)
                            finally:
                                self._remaining_cards = max(0, self._remaining_cards - 1)

                    await asyncio.gather(*(_run_pending_one(cid, tr) for cid, tr in pending_items))
                    self._completed_seq += 1
                    self._last_completed_at = _utc_now_iso()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.warning("pending agent pass skipped", exc_info=True)
                finally:
                    self._running = False
                    self._phase = "idle"
                    self._remaining_cards = 0
        queued_acc = self._queued_manual_account
        if queued_acc and not self._closed and not self._cancel_requested:
            self._queued_manual_account = None
            return await self.run_cycle(queued_acc, manual=True)
        return self.status_snapshot(account_id)

    async def run_cycle(self, account_id: str, *, manual: bool = False) -> dict:
        if not self._should_continue(account_id, manual=manual):
            return self.status_snapshot(account_id)
        async with self._lock:
            if not self._should_continue(account_id, manual=manual):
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
                sync_note = await self._try_local_wechat_sync(account_id, manual=manual)
                note_parts.append(sync_note)
                if not self._should_continue(account_id, manual=manual):
                    return self.status_snapshot(account_id)

                # Step 2: 0-Token deterministic company-level EU-FH & substantive inquiry signal pass (no greeting-only admission)
                self._phase = "patrol"
                model_ready = False
                with closing(open_existing_db(self.database_path)) as conn:
                    seed_res = seed_offline_company_signals(conn, account_id)
                    saved_model, _ = read_saved(conn, account_id)
                    model_ready = bool(saved_model)

                summary["orders_inserted"] += seed_res["orders_captured"]
                summary["patrol_todos"] += seed_res["todos_seeded"]

                # Step 3: Pre-L1 Batch Contact AI Classification + L1/L2 Company Rolling-Memory Engine
                if model_ready and self._should_continue(account_id, manual=manual):
                    creds = (
                        getattr(self.services, "credentials", None)
                        or getattr(self.services, "credential_store", None)
                        or CredentialStore()
                    )
                    self._phase = "classify_contacts"
                    try:
                        from ..contacts.classifier import classify_unknown_contacts_short_conn

                        cls_res = await classify_unknown_contacts_short_conn(
                            self.database_path,
                            account_id,
                            creds,
                            limit=200 if manual else 100,
                            skip_zero_messages=True,
                        )
                        summary["roles_updated"] += int(cls_res.get("rule_updated", 0)) + int(cls_res.get("ai_updated", 0))
                    except Exception:
                        logger.debug("pre-L1 classify_unknown_contacts skipped", exc_info=True)

                    self._phase = "refresh_cards"
                    def _on_progress(phase: str, remaining: int) -> None:
                        self._phase = phase
                        self._remaining_cards = max(0, int(remaining))

                    roll_res = await run_company_rolling_pipeline_short_conn(
                        self.database_path,
                        account_id,
                        creds,
                        on_progress=_on_progress,
                        should_continue=lambda: self._should_continue(account_id, manual=manual),
                    )
                    summary["cards_refreshed"] += roll_res.get("companies_refreshed", 0)
                    summary["roles_updated"] += roll_res.get("companies_seeded", 0)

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

        queued_acc = self._queued_manual_account
        if queued_acc and not self._closed and not self._cancel_requested:
            self._queued_manual_account = None
            return await self.run_cycle(queued_acc, manual=True)
        return self.status_snapshot(account_id)
