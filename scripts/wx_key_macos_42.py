#!/usr/bin/env python3
"""macOS WeChat 4.1.7+ / 4.2.x+ version checker, wx-cli version-guard helper, and key setup wrapper."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import plistlib
import re
import subprocess
import sys

DEFAULT_WECHAT_APP = Path("/Applications/WeChat.app")
_VER_NUM_RE = re.compile(r"\d+")


def parse_wechat_version(version_str: str) -> tuple[int, ...]:
    nums = [int(x) for x in _VER_NUM_RE.findall(version_str or "")]
    return tuple(nums)


def is_supported_macos_wechat_version(version_str: str) -> bool:
    """Return True for macOS WeChat >= 4.1.7 (including 4.1.x and 4.2.x+ such as 4.2.1.12)."""
    parsed = parse_wechat_version(version_str)
    if len(parsed) < 2:
        return False
    major, minor = parsed[0], parsed[1]
    patch = parsed[2] if len(parsed) >= 3 else 0
    if major > 4:
        return True
    if major < 4:
        return False
    if minor > 1:
        return True
    if minor == 1 and patch >= 7:
        return True
    return False


def detect_installed_wechat(app_path: Path = DEFAULT_WECHAT_APP) -> dict[str, object]:
    plist_path = Path(app_path) / "Contents" / "Info.plist"
    if not plist_path.is_file():
        return {"installed": False, "version": "", "supported": False, "is_app_store": False}
    version = ""
    try:
        with plist_path.open("rb") as fp:
            info = plistlib.load(fp)
        if isinstance(info, dict):
            version = str(info.get("CFBundleShortVersionString") or info.get("CFBundleVersion") or "").strip()
    except Exception:
        version = ""
    is_mas = (Path(app_path) / "Contents" / "_MASReceipt" / "receipt").is_file()
    return {
        "installed": True,
        "version": version,
        "supported": is_supported_macos_wechat_version(version),
        "is_app_store": is_mas,
    }


def relax_wx_cli_version_whitelist(source_dir: Path) -> int:
    """Idempotently relax hardcoded `4.1.7`/`4.1.8` prefixes in a local wx-cli checkout to also accept `4.1.`/`4.2.`."""
    root = Path(source_dir)
    if not root.is_dir():
        return 0
    patched_count = 0
    needle = 'v.starts_with("4.1.7") || v.starts_with("4.1.8")'
    replacement = 'v.starts_with("4.1.") || v.starts_with("4.2.") || v.starts_with("4.3.")'
    for rs_file in root.rglob("*.rs"):
        text = rs_file.read_text(encoding="utf-8")
        if needle in text and replacement not in text:
            rs_file.write_text(text.replace(needle, replacement), encoding="utf-8")
            patched_count += 1
    return patched_count


def configure_wx_cli_key(wx_cli_bin: Path, *, key_hex: str = "", wxid: str = "") -> int:
    """Configure or verify saved local database key via `wx-cli` standard CLI commands."""
    binary = Path(wx_cli_bin)
    if not binary.is_file():
        raise FileNotFoundError(f"wx-cli binary not found: {binary}")
    if key_hex.strip():
        cmd = [str(binary), "key", "set", key_hex.strip()]
        if wxid.strip():
            cmd.extend(["--wxid", wxid.strip()])
        subprocess.run(cmd, check=True)
        return 0
    res = subprocess.run([str(binary), "doctor"], capture_output=True, text=True, check=False)
    print(res.stdout or res.stderr, end="")
    return res.returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-wechat", action="store_true", help="输出本机 macOS 微信版本兼容性 JSON")
    parser.add_argument("--relax-source", type=Path, default=None, help="放宽本地 wx-cli 源码的 4.2.x 版本号限制")
    parser.add_argument("--wx-cli-bin", type=Path, default=None, help="wx-cli 可执行文件路径")
    parser.add_argument("--set-key", type=str, default="", help="通过 wx-cli key set 写入本地数据库密钥")
    parser.add_argument("--wxid", type=str, default="", help="可选绑定的工作微信号 wxid")
    args = parser.parse_args(argv)

    if args.relax_source is not None:
        cnt = relax_wx_cli_version_whitelist(args.relax_source)
        print(json.dumps({"relaxed_files": cnt}))
        return 0

    if args.wx_cli_bin is not None:
        return configure_wx_cli_key(args.wx_cli_bin, key_hex=args.set_key, wxid=args.wxid)

    info = detect_installed_wechat()
    print(json.dumps(info, ensure_ascii=False))
    return 0 if info.get("supported") else 1


if __name__ == "__main__":
    raise SystemExit(main())
