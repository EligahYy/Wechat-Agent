"""Local & Cloud configuration; loading settings does not create data or contact services."""

from dataclasses import dataclass
import os
from pathlib import Path
import platform
from typing import Literal


@dataclass(frozen=True, slots=True)
class Settings:
    data_dir: Path
    source_config: Path | None = None
    model_config: Path | None = None
    frontend_dir: Path | None = None
    run_mode: Literal["local", "cloud"] = "local"
    admin_init_username: str = "admin"
    admin_init_password: str = ""
    session_secret: str = ""
    cookie_secure: bool = False

    @property
    def is_cloud_mode(self) -> bool:
        return self.run_mode == "cloud"

    @classmethod
    def load(cls) -> "Settings":
        if platform.system() == "Darwin":
            default_data = Path.home() / "Library/Application Support/Wechat-Agent"
        else:
            default_data = Path.home() / ".local/share/Wechat-Agent"
        data_dir = Path(os.getenv("WECHAT_AGENT_DATA_DIR") or default_data).expanduser().resolve()
        config_dir = Path.cwd() / ".local/config"
        source_config = config_dir / "source.json"
        model_config = config_dir / "model.json"
        raw_mode = (os.getenv("CRM_MODE") or os.getenv("WECHAT_AGENT_MODE") or "local").strip().lower()
        run_mode: Literal["local", "cloud"] = "cloud" if raw_mode == "cloud" else "local"
        raw_secure = (os.getenv("CRM_COOKIE_SECURE") or "").strip().lower()
        cookie_secure = raw_secure in {"1", "true", "yes", "on"}
        return cls(
            data_dir=data_dir,
            source_config=None if run_mode == "cloud" else (source_config if source_config.is_file() else None),
            model_config=None if run_mode == "cloud" else (model_config if model_config.is_file() else None),
            frontend_dir=Path.cwd() / "frontend/dist",
            run_mode=run_mode,
            admin_init_username=(os.getenv("CRM_ADMIN_INIT_USERNAME") or "admin").strip() or "admin",
            admin_init_password=(os.getenv("CRM_ADMIN_INIT_PASSWORD") or "").strip(),
            session_secret=(os.getenv("CRM_SESSION_SECRET") or "").strip(),
            cookie_secure=cookie_secure,
        )
