"""Application factory; startup prepares storage without querying external services."""

from contextlib import asynccontextmanager, closing
import json
import sqlite3

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from ..accounts import AccountError, selected_account
from ..cloud.auth import ensure_cloud_bootstrap, resolve_request_cloud_user
from ..cloud.vault import CloudEncryptedCredentialVault
from ..config import Settings
from ..contacts.service import ContactError
from ..operations.service import OperationError
from ..operations.worker import WorkerRuntime
from ..services import Services
from ..source.adapter import SourceError, WXCLIAdapter
from ..source.probe import SourceConfig
from ..storage.db import SCHEMA_VERSION, migrate, open_db
from ..v2.company_links import atomic_transaction
from ..v2.auto_pipeline import AutoPipelineCoordinator
from .attachments import router as attachments_router
from .cloud_auth_admin import router as cloud_auth_admin_router
from .cloud_collector import router as cloud_collector_router
from .contacts import router as contacts_router
from .imports import router as imports_router
from .messages import router as messages_router
from .model import router as model_router
from .operations import router as operations_router
from .settings import router as settings_router
from .v2_companies import router as v2_companies_router
from .v2_workspace import router as v2_workspace_router

_CLOUD_PUBLIC_API_PATHS = {
    "/api/health",
    "/api/cloud/auth/login",
    "/api/cloud/auth/logout",
}


def create_app(settings: Settings, services: Services | None = None) -> FastAPI:
    database_path = settings.data_dir / "archive.sqlite3"

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        from ..v2.companies_service import (
            repair_false_positive_cross_region_companies,
            repair_ungrounded_company_cargo_and_shipments,
            repair_xml_polluted_contacts_and_messages,
        )

        if app.state.settings.run_mode == "cloud":
            from ..cloud.seed_from_local import auto_seed_cloud_on_first_boot

            auto_seed_cloud_on_first_boot(database_path, settings=app.state.settings)
        with closing(open_db(database_path)) as conn:
            migrate(conn)
            ensure_cloud_bootstrap(conn, app.state.settings)
        with closing(open_db(database_path)) as conn, atomic_transaction(conn):
            if not conn.execute("SELECT 1 FROM cloud_meta WHERE meta_key='startup_repairs_v214'").fetchone():
                repair_xml_polluted_contacts_and_messages(conn)
                repair_false_positive_cross_region_companies(conn)
                repair_ungrounded_company_cargo_and_shipments(conn)
                conn.execute("INSERT INTO cloud_meta(meta_key,int_value) VALUES('startup_repairs_v214',1)")
        if app.state.services.auto_run:
            if app.state.settings.run_mode != "cloud":
                app.state.worker = WorkerRuntime(
                    database_path,
                    app.state.services,
                    lambda conn: selected_account(conn, app.state.settings, app.state.services),
                    on_sync_completed=lambda acc_id: app.state.auto_pipeline.trigger_tick(acc_id, force=True, manual=False),
                )
                app.state.worker.start()
            app.state.auto_pipeline.start()
        try:
            yield
        finally:
            if app.state.auto_pipeline:
                await app.state.auto_pipeline.close()
            if app.state.worker:
                await app.state.worker.close()

    app = FastAPI(title="半托头程CRM", version="1.0.1", lifespan=lifespan)
    app.state.settings = settings
    app.state.services = services if services is not None else Services()
    if settings.run_mode == "cloud" and app.state.services.credential_store is None:
        app.state.services.credential_store = CloudEncryptedCredentialVault(
            settings.data_dir / "cloud_credentials.vault",
            settings.session_secret,
        )
    app.state.database_path = database_path
    app.state.worker = None
    app.state.auto_pipeline = AutoPipelineCoordinator(
        database_path=database_path,
        settings=app.state.settings,
        services=app.state.services,
        worker_getter=lambda: app.state.worker,
    )
    if services is None and settings.run_mode != "cloud":
        def source_factory(account_id):
            path = app.state.settings.source_config
            try:
                values = json.loads(path.read_text()) if path else {}
                config = SourceConfig.model_validate(values)
            except (OSError, ValueError, TypeError):
                raise SourceError("source_config_invalid") from None
            if config.expected_account_id and config.expected_account_id != account_id:
                raise SourceError("source_account_mismatch")
            config = config.model_copy(update={"expected_account_id": account_id})
            return WXCLIAdapter(config)

        app.state.services.source_factory = source_factory

    app.include_router(cloud_auth_admin_router)
    app.include_router(cloud_collector_router)
    app.include_router(contacts_router)
    app.include_router(messages_router)
    app.include_router(imports_router)
    app.include_router(attachments_router)
    app.include_router(operations_router)
    app.include_router(settings_router)
    app.include_router(model_router)
    app.include_router(v2_workspace_router)
    app.include_router(v2_companies_router)

    @app.exception_handler(AccountError)
    async def account_error(request, error):
        return JSONResponse(status_code=error.status, content={
            "code": error.code, "message": "工作账号不可用，请检查账号配置", "details": {}})

    @app.exception_handler(OperationError)
    async def operation_error(request, error):
        return JSONResponse(status_code=error.status, content={
            "code": error.code, "message": "操作未完成，请核对当前状态", "details": error.details})

    @app.exception_handler(ContactError)
    async def contact_error(request, error):
        return JSONResponse(status_code=error.status, content={
            "code": error.code, "message": "联系人操作未完成，请检查账号或当前状态", "details": {}})

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, error):
        fields = []
        for item in error.errors():
            path = list(item["loc"])
            if item["type"] == "extra_forbidden":
                path[-1] = "unknown_field"
            fields.append({"path": path, "type": item["type"]})
        return JSONResponse(status_code=422, content={
            "code": "validation_error", "message": "请检查输入", "details": {"fields": fields}})

    @app.get("/api/health")
    def health():
        try:
            with closing(sqlite3.connect(database_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
                row = conn.execute("SELECT version FROM schema_version WHERE singleton=1").fetchone()
            version = row[0] if row else None
        except sqlite3.Error:
            return JSONResponse(status_code=503, content={
                "code": "database_unavailable", "message": "本地数据库不可用", "details": {}})
        if version != SCHEMA_VERSION:
            return JSONResponse(status_code=503, content={
                "code": "database_schema_mismatch", "message": "数据库版本不匹配", "details": {}})
        return {"status": "ok", "schema_version": version}

    @app.middleware("http")
    async def cloud_auth_and_shell_headers(request, call_next):
        path = request.url.path
        if (
            app.state.settings.run_mode == "cloud"
            and path.startswith("/api/")
            and path not in _CLOUD_PUBLIC_API_PATHS
            and not path.startswith("/api/collector/v1/")
        ):
            user = resolve_request_cloud_user(request)
            if user is None:
                return JSONResponse(
                    status_code=401,
                    content={"code": "auth_required", "message": "请先登录云端工作台", "details": {}},
                )
            # Global model config & contact purge/directory administration require admin in cloud mode
            if path.startswith("/api/model") and request.method != "GET" and user.role != "admin":
                return JSONResponse(
                    status_code=403,
                    content={"code": "forbidden_admin_only", "message": "仅管理员可修改全局模型配置", "details": {}},
                )

        response = await call_next(request)
        ctype = response.headers.get("content-type", "")
        if ctype.startswith("text/html"):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response

    if settings.frontend_dir and (settings.frontend_dir / "index.html").is_file():
        app.mount("/", StaticFiles(directory=settings.frontend_dir, html=True), name="desktop")
    return app


def app_factory() -> FastAPI:
    return create_app(Settings.load())
