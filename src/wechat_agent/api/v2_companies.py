"""Scheme-A Company-Centric REST API:
- GET /api/v2/todos/feed (Level-1 Todo Stream)
- GET/POST /api/v2/companies (Level-1 Company Card Library & manual creation)
- GET/PATCH/DELETE /api/v2/companies/{company_id} (Level-2 Full-Width Company Bento Room)
- POST /api/v2/companies/batch-delete & POST /api/v2/companies/{company_id}/merge
- Contacts, Merge Suggestions, Shops, Shipments, Todos, Logs, and Manual AI Refresh endpoints.
"""
from __future__ import annotations

from contextlib import closing
import sqlite3
from typing import Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from ..accounts import authorize_account
from ..model.contracts import ModelCallError
from ..model.credentials import CredentialStore
from ..operations.service import OperationError
from ..storage.db import open_existing_db
from ..v2.companies_service import (
    UNSET,
    add_company_log,
    batch_update_company_todos,
    bind_company_contact,
    create_company,
    create_company_todo,
    create_or_update_shipment,
    delete_companies,
    delete_company_shipment,
    delete_company_shop,
    dismiss_all_merge_suggestions,
    get_company_detail,
    list_companies,
    list_contact_candidates,
    list_todos_feed,
    merge_companies,
    preview_price_card_push,
    push_price_card_to_unconverted,
    resolve_merge_suggestion,
    unbind_company_contact,
    update_company,
    update_company_todo,
    upsert_company_shop,
)
from ..v2.business_agent import heal_bound_company_group_watermarks, run_company_business_agent
from ..v2.rolling_engine import (
    _make_default_llm_caller,
    clear_company_agent_failure,
    seed_offline_company_signals,
)
from .v2_workspace import _try_sync_merchant_cluster_messages
from ..v2.summarizer import _load_model_request_config

router = APIRouter(prefix="/api/v2", tags=["v2-companies"])


def _auth(conn, request: Request, account_id: str) -> None:
    authorize_account(conn, request.app.state.settings, request.app.state.services, account_id)


def _translate_err(exc: Exception) -> OperationError:
    if isinstance(exc, KeyError):
        return OperationError(str(exc.args[0]) if exc.args else "not_found", 404)
    if isinstance(exc, ValueError):
        return OperationError(str(exc), 422)
    if isinstance(exc, sqlite3.IntegrityError):
        return OperationError("resource_conflict", 409)
    return OperationError("internal_error", 500)


class CreateCompanyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    company_name: str = Field(min_length=1, max_length=120)
    stage: str = "新建联"
    primary_contact_id: str | None = None
    manual_note: str = ""


class PatchCompanyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    company_name: str | None = None
    accept_suggested_name: bool = False
    dismiss_suggested_name: bool = False
    stage: str | None = None
    manual_note: str | None = None
    rolling_memory: str | None = None
    primary_contact_id: str | None = None
    target_markets: str | None = None
    preferred_channels: str | None = None
    cargo_category: str | None = None
    typical_volume: str | None = None
    latest_quote_summary: str | None = None
    blocker_type: str | None = None
    blocker_note: str | None = None
    followup_mode: str | None = None
    unlock_blocker: bool = False


class MergeCompanyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    source_company_id: str = Field(min_length=1, max_length=128)


class BatchDeleteCompaniesBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    company_ids: list[str] = Field(min_length=1, max_length=200)
    mark_contacts_role: Literal["provider", "platform", "unknown"] | None = "unknown"
    exclude_groups: bool = True


class BindContactBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    contact_id: str = Field(min_length=1, max_length=512)
    set_primary: bool = False


class ResolveMergeSuggestionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    action: Literal["accept", "split", "dismiss", "mark_platform", "mark_provider", "mark_unknown"]


class DismissAllMergeSuggestionsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)


class UpsertShopBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    shop_id: str = Field(min_length=1, max_length=120)
    shop_name: str = ""
    merchant_entity_id: str = ""
    route_note: str = ""


class PatchShopBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    shop_name: str = ""
    merchant_entity_id: str = ""
    route_note: str = ""


class CreateShipmentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    shop_id: str = ""
    event_date: str | None = None
    status: str = "intent"
    order_no: str = ""
    channel: str = ""
    cargo_summary: str = ""
    target_warehouse: str = ""
    quote_note: str = ""
    evidence_msg_ids: list[str] = Field(default_factory=list)


class PatchShipmentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    shop_id: str | None = None
    event_date: str | None = None
    status: str | None = None
    order_no: str | None = None
    channel: str | None = None
    cargo_summary: str | None = None
    target_warehouse: str | None = None
    quote_note: str | None = None


class CreateTodoBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    title: str = Field(min_length=1, max_length=240)
    kind: str = "manual"
    reason: str = ""
    due_date: str | None = None
    contact_id: str | None = None
    evidence_msg_id: str | None = None


class PatchTodoBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    title: str | None = None
    due_date: str | None = Field(default=None)
    clear_due_date: bool = False
    status: str | None = None
    completion_note: str | None = None
    park_price_card: bool = False


class PriceCardPushBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    note: str = Field(default="", max_length=120)
    refresh_existing: bool = False


class CreateLogBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    note: str = Field(min_length=1, max_length=1000)
    action_type: Literal["check_in", "note"] = "note"


class RefreshCompanyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)


@router.get("/todos/feed")
def get_todos_feed(
    request: Request,
    account_id: str = Query(min_length=1, max_length=512),
    include_scheduled: bool = Query(default=True),
):
    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        _auth(conn, request, account_id)
        return list_todos_feed(conn, account_id, include_scheduled=include_scheduled)


@router.get("/campaigns/price-card-preview")
def get_price_card_preview(request: Request, account_id: str = Query(min_length=1, max_length=512)):
    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        _auth(conn, request, account_id)
        return preview_price_card_push(conn, account_id)


@router.post("/campaigns/price-card-push")
def post_price_card_push(request: Request, body: PriceCardPushBody):
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        _auth(conn, request, body.account_id)
        try:
            return push_price_card_to_unconverted(conn, body.account_id, note=body.note, refresh_in_progress=body.refresh_existing)
        except (KeyError, ValueError, sqlite3.IntegrityError) as exc:
            raise _translate_err(exc) from None


@router.get("/companies")
def get_companies_list(
    request: Request,
    account_id: str = Query(min_length=1, max_length=512),
    stage: str = Query(default="all", max_length=32),
    q: str = Query(default="", max_length=200),
):
    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        _auth(conn, request, account_id)
        return list_companies(conn, account_id, stage=stage, q=q)


@router.post("/companies")
def post_create_company(request: Request, body: CreateCompanyBody):
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        _auth(conn, request, body.account_id)
        try:
            return create_company(
                conn,
                body.account_id,
                body.company_name,
                stage=body.stage,
                name_confirmed=True,
                primary_contact_id=body.primary_contact_id,
                manual_note=body.manual_note,
            )
        except (KeyError, ValueError, sqlite3.IntegrityError) as exc:
            raise _translate_err(exc) from None


@router.post("/companies/batch-delete")
def post_batch_delete_companies(request: Request, body: BatchDeleteCompaniesBody):
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        _auth(conn, request, body.account_id)
        return delete_companies(
            conn,
            body.account_id,
            body.company_ids,
            mark_contacts_role=body.mark_contacts_role,
            exclude_groups=body.exclude_groups,
        )


@router.get("/companies/{company_id}")
def get_company_bento_room(
    request: Request,
    company_id: str,
    account_id: str = Query(min_length=1, max_length=512),
):
    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        _auth(conn, request, account_id)
        try:
            return get_company_detail(conn, account_id, company_id)
        except (KeyError, ValueError, sqlite3.IntegrityError) as exc:
            raise _translate_err(exc) from None


@router.patch("/companies/{company_id}")
def patch_company(request: Request, company_id: str, body: PatchCompanyBody):
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        _auth(conn, request, body.account_id)
        try:
            return update_company(
                conn,
                body.account_id,
                company_id,
                company_name=body.company_name,
                accept_suggested_name=body.accept_suggested_name,
                dismiss_suggested_name=body.dismiss_suggested_name,
                stage=body.stage,
                manual_note=body.manual_note,
                rolling_memory=body.rolling_memory,
                primary_contact_id=body.primary_contact_id,
                target_markets=body.target_markets,
                preferred_channels=body.preferred_channels,
                cargo_category=body.cargo_category,
                typical_volume=body.typical_volume,
                latest_quote_summary=body.latest_quote_summary,
                blocker_type=body.blocker_type,
                blocker_note=body.blocker_note,
                followup_mode=body.followup_mode,
                unlock_blocker=body.unlock_blocker,
            )
        except (KeyError, ValueError, sqlite3.IntegrityError) as exc:
            raise _translate_err(exc) from None


@router.delete("/companies/{company_id}")
def delete_single_company(
    request: Request,
    company_id: str,
    account_id: str = Query(min_length=1, max_length=512),
    mark_contacts_role: str = Query(default="unknown", max_length=32),
):
    role_opt = mark_contacts_role if mark_contacts_role in ("provider", "platform", "unknown") else None
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        _auth(conn, request, account_id)
        return delete_companies(conn, account_id, [company_id], mark_contacts_role=role_opt, exclude_groups=True)


@router.post("/companies/{company_id}/merge")
def post_merge_company(request: Request, company_id: str, body: MergeCompanyBody):
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        _auth(conn, request, body.account_id)
        try:
            res = merge_companies(conn, body.account_id, company_id, body.source_company_id)
        except (KeyError, ValueError, sqlite3.IntegrityError) as exc:
            raise _translate_err(exc) from None
    _notify_agent_if_active(request, body.account_id)
    return res


def _notify_agent_if_active(request: Request, account_id: str) -> None:
    if not getattr(request.app.state.services, "auto_run", False):
        return
    coord = getattr(request.app.state, "auto_pipeline", None)
    if coord is not None and hasattr(coord, "notify_pending_agent"):
        coord.notify_pending_agent(account_id)


@router.post("/companies/{company_id}/refresh")
async def post_refresh_company(request: Request, company_id: str, body: RefreshCompanyBody):
    creds = (
        getattr(request.app.state.services, "credentials", None)
        or getattr(request.app.state.services, "credential_store", None)
        or CredentialStore()
    )
    db_path = request.app.state.database_path
    clear_company_agent_failure(body.account_id, company_id)
    primary_cid = ""
    bound_cids: list[str] = []
    with closing(open_existing_db(db_path)) as conn:
        _auth(conn, request, body.account_id)
        co_row = conn.execute(
            "SELECT primary_contact_id FROM companies WHERE account_id = ? AND company_id = ?",
            (body.account_id, company_id),
        ).fetchone()
        if co_row is None:
            raise OperationError("company_not_found", 404)
        bound_cids = [
            str(r[0])
            for r in conn.execute(
                "SELECT contact_id FROM company_contacts WHERE account_id = ? AND company_id = ?",
                (body.account_id, company_id),
            ).fetchall()
        ]
        primary_cid = str(co_row["primary_contact_id"] or (bound_cids[0] if bound_cids else ""))

    if primary_cid and bound_cids:
        await _try_sync_merchant_cluster_messages(request.app, body.account_id, primary_cid, bound_cids)

    with closing(open_existing_db(db_path)) as conn:
        heal_bound_company_group_watermarks(conn, body.account_id, company_id=company_id)
        seed_offline_company_signals(conn, body.account_id)
        try:
            cfg = _load_model_request_config(conn, body.account_id, creds)
        except ModelCallError as exc:
            raise OperationError(exc.code, 422) from None
    caller = _make_default_llm_caller(cfg)
    try:
        res = await run_company_business_agent(
            db_path, body.account_id, company_id, llm_caller=caller, trigger="manual_refresh"
        )
        if not res.get("updated") and res.get("reason") == "agent_no_commit":
            raise OperationError("output_invalid", 502)
        with closing(open_existing_db(db_path, readonly=True)) as ro_conn, ro_conn:
            ro_conn.execute("BEGIN")
            return get_company_detail(ro_conn, body.account_id, company_id)
    except ModelCallError as exc:
        raise OperationError(exc.code, 502) from None
    except (KeyError, ValueError, sqlite3.IntegrityError) as exc:
        raise _translate_err(exc) from None


@router.get("/companies/{company_id}/contact-candidates")
def get_company_contact_candidates(
    request: Request,
    company_id: str,
    account_id: str = Query(min_length=1, max_length=512),
    q: str = Query(default="", max_length=120),
    scope: Literal["candidates", "shared_groups"] = Query(default="candidates"),
):
    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        _auth(conn, request, account_id)
        try:
            return {"items": list_contact_candidates(conn, account_id, company_id, q=q, scope=scope)}
        except (KeyError, ValueError, sqlite3.IntegrityError) as exc:
            raise _translate_err(exc) from None


@router.post("/companies/{company_id}/contacts")
def post_bind_contact(request: Request, company_id: str, body: BindContactBody):
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        _auth(conn, request, body.account_id)
        try:
            res = bind_company_contact(
                conn, body.account_id, company_id, body.contact_id, set_primary=body.set_primary
            )
        except (KeyError, ValueError, sqlite3.IntegrityError) as exc:
            raise _translate_err(exc) from None
    _notify_agent_if_active(request, body.account_id)
    return res


@router.delete("/companies/{company_id}/contacts/{contact_id}")
def delete_unbind_contact(
    request: Request,
    company_id: str,
    contact_id: str,
    account_id: str = Query(min_length=1, max_length=512),
):
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        _auth(conn, request, account_id)
        try:
            return unbind_company_contact(conn, account_id, company_id, contact_id)
        except (KeyError, ValueError, sqlite3.IntegrityError) as exc:
            raise _translate_err(exc) from None


@router.post("/companies/{company_id}/merge-suggestions/dismiss-all")
def post_dismiss_all_merge_suggestions(
    request: Request,
    company_id: str,
    body: DismissAllMergeSuggestionsBody,
):
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        _auth(conn, request, body.account_id)
        try:
            return dismiss_all_merge_suggestions(conn, body.account_id, company_id)
        except (KeyError, ValueError, sqlite3.IntegrityError) as exc:
            raise _translate_err(exc) from None


@router.post("/companies/{company_id}/merge-suggestions/{contact_id}/resolve")
def post_resolve_merge_suggestion(
    request: Request,
    company_id: str,
    contact_id: str,
    body: ResolveMergeSuggestionBody,
):
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        _auth(conn, request, body.account_id)
        try:
            res = resolve_merge_suggestion(conn, body.account_id, company_id, contact_id, body.action)
        except (KeyError, ValueError, sqlite3.IntegrityError) as exc:
            raise _translate_err(exc) from None
    if body.action == "accept":
        _notify_agent_if_active(request, body.account_id)
    return res


@router.post("/companies/{company_id}/shops")
def post_upsert_shop(request: Request, company_id: str, body: UpsertShopBody):
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        _auth(conn, request, body.account_id)
        try:
            return upsert_company_shop(
                conn,
                body.account_id,
                company_id,
                body.shop_id,
                shop_name=body.shop_name,
                merchant_entity_id=body.merchant_entity_id,
                route_note=body.route_note,
            )
        except (KeyError, ValueError, sqlite3.IntegrityError) as exc:
            raise _translate_err(exc) from None


@router.patch("/companies/{company_id}/shops/{shop_id}")
def patch_shop(request: Request, company_id: str, shop_id: str, body: PatchShopBody):
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        _auth(conn, request, body.account_id)
        try:
            return upsert_company_shop(
                conn,
                body.account_id,
                company_id,
                shop_id,
                shop_name=body.shop_name,
                merchant_entity_id=body.merchant_entity_id,
                route_note=body.route_note,
            )
        except (KeyError, ValueError, sqlite3.IntegrityError) as exc:
            raise _translate_err(exc) from None


@router.delete("/companies/{company_id}/shops/{shop_id}")
def delete_shop_route(
    request: Request,
    company_id: str,
    shop_id: str,
    account_id: str = Query(min_length=1, max_length=512),
):
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        _auth(conn, request, account_id)
        try:
            delete_company_shop(conn, account_id, company_id, shop_id)
            return {"deleted": True, "shop_id": shop_id}
        except (KeyError, ValueError, sqlite3.IntegrityError) as exc:
            raise _translate_err(exc) from None


@router.post("/companies/{company_id}/shipments")
def post_create_shipment(request: Request, company_id: str, body: CreateShipmentBody):
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        _auth(conn, request, body.account_id)
        try:
            return create_or_update_shipment(
                conn,
                body.account_id,
                company_id,
                shop_id=body.shop_id,
                event_date=body.event_date,
                status=body.status,
                order_no=body.order_no,
                channel=body.channel,
                cargo_summary=body.cargo_summary,
                target_warehouse=body.target_warehouse,
                quote_note=body.quote_note,
                evidence_msg_ids=body.evidence_msg_ids,
                source="manual",
            )
        except (KeyError, ValueError, sqlite3.IntegrityError) as exc:
            raise _translate_err(exc) from None


@router.patch("/companies/{company_id}/shipments/{shipment_id}")
def patch_shipment_route(request: Request, company_id: str, shipment_id: str, body: PatchShipmentBody):
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        _auth(conn, request, body.account_id)
        try:
            return create_or_update_shipment(
                conn,
                body.account_id,
                company_id,
                shipment_id=shipment_id,
                shop_id=body.shop_id,
                event_date=body.event_date,
                status=body.status,
                order_no=body.order_no,
                channel=body.channel,
                cargo_summary=body.cargo_summary,
                target_warehouse=body.target_warehouse,
                quote_note=body.quote_note,
                source="manual",
            )
        except (KeyError, ValueError, sqlite3.IntegrityError) as exc:
            raise _translate_err(exc) from None


@router.delete("/companies/{company_id}/shipments/{shipment_id}")
def delete_shipment_route(
    request: Request,
    company_id: str,
    shipment_id: str,
    account_id: str = Query(min_length=1, max_length=512),
):
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        _auth(conn, request, account_id)
        try:
            delete_company_shipment(conn, account_id, company_id, shipment_id)
            return {"deleted": True, "shipment_id": shipment_id}
        except (KeyError, ValueError, sqlite3.IntegrityError) as exc:
            raise _translate_err(exc) from None


@router.post("/companies/{company_id}/todos")
def post_create_todo(request: Request, company_id: str, body: CreateTodoBody):
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        _auth(conn, request, body.account_id)
        try:
            return create_company_todo(
                conn,
                body.account_id,
                company_id,
                title=body.title,
                kind=body.kind,
                reason=body.reason,
                due_date=body.due_date,
                contact_id=body.contact_id,
                evidence_msg_id=body.evidence_msg_id,
                source="manual",
            )
        except (KeyError, ValueError, sqlite3.IntegrityError) as exc:
            raise _translate_err(exc) from None


class BatchCompanyTodosBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=512)
    todo_ids: list[str] = Field(min_length=1, max_length=500)
    action: Literal["dismiss", "done", "snooze", "park_price_card"]
    due_date: str | None = None


@router.post("/company-todos/batch")
def post_batch_company_todos(request: Request, body: BatchCompanyTodosBody):
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        _auth(conn, request, body.account_id)
        try:
            res = batch_update_company_todos(
                conn,
                body.account_id,
                body.todo_ids,
                action=body.action,
                due_date=body.due_date,
            )
        except (KeyError, ValueError, sqlite3.IntegrityError) as exc:
            raise _translate_err(exc) from None
    if body.action == "done":
        _notify_agent_if_active(request, body.account_id)
    return res


@router.patch("/company-todos/{todo_id}")
def patch_company_todo_route(request: Request, todo_id: str, body: PatchTodoBody):
    due_arg = None if body.clear_due_date else (body.due_date if body.due_date is not None else UNSET)
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        _auth(conn, request, body.account_id)
        try:
            res = update_company_todo(
                conn,
                body.account_id,
                todo_id,
                title=body.title,
                due_date=due_arg,
                status=body.status,
                completion_note=body.completion_note,
                park_price_card=body.park_price_card,
            )
        except (KeyError, ValueError, sqlite3.IntegrityError) as exc:
            raise _translate_err(exc) from None
    if body.status == "done" and not body.park_price_card:
        _notify_agent_if_active(request, body.account_id)
    return res


@router.post("/companies/{company_id}/logs")
def post_create_log(request: Request, company_id: str, body: CreateLogBody):
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        _auth(conn, request, body.account_id)
        try:
            res = add_company_log(conn, body.account_id, company_id, note=body.note, action_type=body.action_type)
        except (KeyError, ValueError, sqlite3.IntegrityError) as exc:
            raise _translate_err(exc) from None
    _notify_agent_if_active(request, body.account_id)
    return res
