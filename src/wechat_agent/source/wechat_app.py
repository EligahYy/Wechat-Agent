"""Inspect local macOS WeChat.app bundle version and installation channel without launching WeChat."""
from __future__ import annotations

from pathlib import Path
import plistlib

DEFAULT_WECHAT_APP_PATH = Path("/Applications/WeChat.app")


def detect_macos_wechat_app(app_path: Path = DEFAULT_WECHAT_APP_PATH) -> dict:
    """Read WeChat.app Info.plist version and Mac App Store receipt marker if present."""
    base = Path(app_path)
    plist_path = base / "Contents" / "Info.plist"
    if not plist_path.is_file():
        return {"installed": False, "version": "", "is_app_store": False}
    version = ""
    try:
        with plist_path.open("rb") as handle:
            info = plistlib.load(handle)
        if isinstance(info, dict):
            raw_ver = info.get("CFBundleShortVersionString") or info.get("CFBundleVersion") or ""
            version = str(raw_ver).strip()
    except Exception:
        version = ""
    is_mas = (base / "Contents" / "_MASReceipt" / "receipt").is_file()
    return {
        "installed": True,
        "version": version,
        "is_app_store": is_mas,
    }
