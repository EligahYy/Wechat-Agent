#!/usr/bin/env python3
"""Idempotent one-click deployment & environment initializer for 半托头程CRM Local Edition (macOS)."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import subprocess
import sys
import time
from typing import Callable
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from wechat_agent.api.v2_workspace import detect_local_ffmpeg
from wechat_agent.config import Settings
from wechat_agent.source.probe import SourceConfig
from wechat_agent.source.wechat_app import DEFAULT_WECHAT_APP_PATH, detect_macos_wechat_app
from wechat_agent.storage.db import SCHEMA_VERSION, migrate, open_db

MIN_NODE_TUPLE = (24, 14, 1)


def parse_and_check_node_version(raw_version: str) -> tuple[bool, str]:
    """Verify Node.js version string meets the >= 24.14.1 engine floor."""
    cleaned = raw_version.strip().lstrip("vV")
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)", cleaned)
    if not match:
        return False, cleaned
    version_tuple = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    return version_tuple >= MIN_NODE_TUPLE, f"{version_tuple[0]}.{version_tuple[1]}.{version_tuple[2]}"


def is_wx_cli_already_installed(managed_dir: Path, manifest: dict) -> bool:
    """Return True when managed wx-cli binary & installed.json match pinned manifest and binary sha256."""
    bin_path = managed_dir / "bin/wx-cli"
    meta_path = managed_dir / "installed.json"
    if not bin_path.is_file() or not os.access(bin_path, os.X_OK) or not meta_path.is_file():
        return False
    try:
        installed = json.loads(meta_path.read_text(encoding="utf-8"))
        actual_sha = hashlib.sha256(bin_path.read_bytes()).hexdigest()
    except (OSError, ValueError, TypeError):
        return False
    return (
        installed.get("base_commit") == manifest.get("base_commit")
        and installed.get("patch_sha256") == manifest.get("patch_sha256")
        and installed.get("binary_sha256") == actual_sha
    )


def _probe_wx_health_once(base_url: str, timeout: float = 1.0) -> dict | None:
    """Perform a proxy-free loopback GET to /api/v1/health and extract current_account info."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = f"{base_url.rstrip('/')}/api/v1/health"
    req = urllib.request.Request(url, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            payload = json.loads(resp.read().decode("utf-8"))
    except (OSError, ValueError, urllib.error.URLError):
        return None
    if not isinstance(payload, dict):
        return None
    acct = payload.get("current_account")
    if not isinstance(acct, dict):
        return None
    wxid = str(acct.get("wxid") or "").strip()
    if not wxid:
        return None
    return {
        "wxid": wxid,
        "name": str(acct.get("name") or "").strip(),
        "cli_version": str(payload.get("cli_version") or "").strip(),
    }


def _pick_free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def detect_logged_in_wechat_account(
    wx_bin: Path,
    base_url: str = "http://127.0.0.1:9100",
    *,
    timeout_seconds: float = 5.0,
) -> dict | None:
    """Auto-detect currently logged-in macOS WeChat wxid via running wx-cli or short ephemeral probe."""
    live = _probe_wx_health_once(base_url, timeout=1.0)
    if live is not None:
        return live

    if not wx_bin.is_file() or not os.access(wx_bin, os.X_OK):
        return None

    port = _pick_free_loopback_port()
    ephemeral_url = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [str(wx_bin), "server", "run", "--host", "127.0.0.1", "--port", str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + max(0.5, timeout_seconds)
        while time.monotonic() < deadline:
            detected = _probe_wx_health_once(ephemeral_url, timeout=0.6)
            if detected is not None:
                return detected
            if proc.poll() is not None:
                return None
            time.sleep(0.15)
        return None
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2.5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1.0)


def resolve_account_for_deploy(
    *,
    cfg_path: Path,
    account_arg: str | None,
    overwrite_account: bool,
    auto_account: bool,
    is_tty: bool,
    detector: Callable[[], dict | None],
    input_fn: Callable[[str], str] = input,
) -> tuple[str | None, str | None]:
    """Determine (account_id, display_name) via CLI flag, existing source.json, or live wx-cli detection."""
    existing_account: str | None = None
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                val = str(raw.get("expected_account_id") or "").strip()
                existing_account = val or None
        except (OSError, ValueError):
            existing_account = None

    if account_arg and account_arg.strip():
        chosen = account_arg.strip()
        if existing_account and not overwrite_account and existing_account != chosen:
            return existing_account, None
        return chosen, None

    if existing_account and not overwrite_account:
        return existing_account, None

    detected = detector()
    if detected and detected.get("wxid"):
        wxid = detected["wxid"]
        name = detected.get("name") or ""
        label = f"{name} ({wxid})" if name else wxid
        print(f"  - 自动识别到当前已登录桌面微信: {label}")
        if auto_account:
            return wxid, name or None
        if is_tty:
            try:
                entered = input_fn(
                    f"  ? 直接按回车即可绑定 [{label}]，或输入其他 wxid（输入 - 暂不绑定）: "
                ).strip()
            except EOFError:
                return wxid, name or None
            if not entered:
                return wxid, name or None
            if entered == "-":
                return None, None
            return entered, None
        return None, None

    if is_tty:
        print("  - 暂未探测到已登录的桌面微信（提示：必须绑定底层 wxid_xxx，不可填自定义修改后的微信号）")
        try:
            entered = input_fn(
                "  ? 现在登录桌面微信后直接按回车可重新自动识别，或手动输入 wxid（输入 - 跳过，启动时将自动识别）: "
            ).strip()
        except EOFError:
            return None, None
        if entered == "-":
            return None, None
        if entered:
            return entered, None
        # User logged into WeChat and pressed Enter -> retry detection once!
        retry = detector()
        if retry and retry.get("wxid"):
            r_wxid = retry["wxid"]
            r_name = retry.get("name") or ""
            r_label = f"{r_name} ({r_wxid})" if r_name else r_wxid
            print(f"  - 已自动识别并绑定当前登录微信: {r_label}")
            return r_wxid, r_name or None
        print("  - 仍未检测到桌面微信登录，后续运行 `bash scripts/start-local.sh` 时将自动识别并绑定。")
    return None, None


def ensure_source_config(
    cfg_path: Path,
    *,
    account_id: str | None,
    base_url: str | None,
    overwrite_account: bool = False,
) -> dict:
    """Create or safely update .local/config/source.json with strict loopback validation."""
    existing: dict = {}
    if cfg_path.is_file():
        existing = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(existing, dict):
            raise ValueError("invalid_existing_source_config")

    merged = dict(existing)
    if base_url:
        merged["base_url"] = base_url.strip()
    elif "base_url" not in merged:
        merged["base_url"] = "http://127.0.0.1:9100"

    if account_id and account_id.strip():
        if overwrite_account or not merged.get("expected_account_id"):
            merged["expected_account_id"] = account_id.strip()

    validated = SourceConfig.model_validate(merged)
    payload = validated.model_dump(exclude_none=True)
    # Omit default timeout_seconds unless user explicitly configured a custom value
    if "timeout_seconds" not in existing and payload.get("timeout_seconds") == 5.0:
        payload.pop("timeout_seconds", None)

    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload


def initialize_local_database(
    data_dir: Path,
    *,
    account_id: str | None = None,
    display_name: str | None = None,
) -> tuple[Path, int]:
    """Create or migrate local archive.sqlite3 smoothly to current SCHEMA_VERSION and seed bound account row."""
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        row = conn.execute("SELECT version FROM schema_version WHERE singleton=1").fetchone()
        version = int(row[0]) if row else 0
        if account_id and account_id.strip():
            clean_id = account_id.strip()
            clean_name = (display_name or "").strip() or None
            with conn:
                conn.execute(
                    "INSERT INTO accounts(account_id, display_name) VALUES (?, ?) "
                    "ON CONFLICT(account_id) DO UPDATE SET "
                    "display_name = COALESCE(accounts.display_name, excluded.display_name)",
                    (clean_id, clean_name),
                )
    if version != SCHEMA_VERSION:
        raise RuntimeError(f"schema_migration_mismatch: expected {SCHEMA_VERSION}, got {version}")
    return db_path, version


def _frontend_needs_build(frontend_dir: Path, *, force: bool = False) -> bool:
    dist_index = frontend_dir / "dist/index.html"
    if force or not dist_index.is_file():
        return True
    dist_mtime = dist_index.stat().st_mtime
    watch_paths = [
        frontend_dir / "index.html",
        frontend_dir / "package.json",
        frontend_dir / "package-lock.json",
        frontend_dir / "vite.config.ts",
    ]
    for p in watch_paths:
        if p.is_file() and p.stat().st_mtime > dist_mtime:
            return True
    src_dir = frontend_dir / "src"
    if src_dir.is_dir():
        for p in src_dir.rglob("*"):
            if p.is_file() and p.stat().st_mtime > dist_mtime:
                return True
    return False


def _step(title: str) -> None:
    print(f"\n==> {title}", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="半托头程CRM macOS 本地版一键部署与初始化工具")
    parser.add_argument("--account", help="绑定工作微信账号 ID（wxid_xxx）；不传则自动探测当前登录桌面微信")
    parser.add_argument("--auto-account", action="store_true", help="非交互模式下自动绑定探测到的当前登录微信 wxid")
    parser.add_argument("--overwrite-account", action="store_true", help="强制覆盖已有 source.json 中的绑定账号")
    parser.add_argument("--source-url", help="本机 wx-cli loopback 地址（默认 http://127.0.0.1:9100）")
    parser.add_argument("--transport", choices=("https", "ssh"), default="https", help="拉取 wx-cli 上游源码协议")
    parser.add_argument("--rebuild-wx-cli", action="store_true", help="强制重新编译补丁版 wx-cli")
    parser.add_argument("--rebuild-frontend", action="store_true", help="强制重新安装并构建前端静态包")
    parser.add_argument("--skip-wx-cli", action="store_true", help="跳过 wx-cli 编译步骤（仅构建前后端与数据库）")
    parser.add_argument("--skip-frontend", action="store_true", help="跳过前端依赖安装与静态资源构建")
    parser.add_argument("--run-tests", action="store_true", help="部署完成后执行全量前后端自动化测试套件")
    parser.add_argument("--start", action="store_true", help="部署完成后立即调用 scripts/start-local.sh 启动服务")
    args = parser.parse_args(argv)

    manifest_path = ROOT / "patches/wx-cli/manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    managed_dir = ROOT / ".local/tools/wx-cli" / manifest["version"]
    wx_bin = managed_dir / "bin/wx-cli"
    need_wx_build = (not args.skip_wx_cli) and (args.rebuild_wx_cli or not is_wx_cli_already_installed(managed_dir, manifest))

    _step("1/5 预检运行环境与媒体解码组件")
    sys_name = platform.system()
    print(f"  - 操作系统: {sys_name} ({platform.machine()})")
    print(f"  - Python: {sys.version.split()[0]} ({sys.executable})")

    missing_tools: list[str] = []
    if not args.skip_frontend:
        node_bin = shutil.which("node")
        npm_bin = shutil.which("npm")
        if not node_bin or not npm_bin:
            missing_tools.append("Node.js >= 24.14.1（请执行: brew install node）")
        else:
            raw_node = subprocess.check_output([node_bin, "--version"], text=True).strip()
            ok_node, norm_node = parse_and_check_node_version(raw_node)
            if not ok_node:
                missing_tools.append(f"Node.js 版本升级至 >= 24.14.1（当前 {raw_node}，请执行: brew upgrade node）")
            else:
                print(f"  - Node.js: v{norm_node} (满足 >= 24.14.1)")

    if need_wx_build:
        if shutil.which("cargo") is None:
            missing_tools.append("Rust/Cargo 编译工具链（首次编译 wx-cli 需要，请执行: brew install rust）")
        else:
            raw_cargo = subprocess.check_output(["cargo", "--version"], text=True).strip()
            print(f"  - Rust/Cargo: {raw_cargo}")
        if sys_name == "Darwin" and shutil.which("cc") is None:
            missing_tools.append("Apple Command Line Tools（请执行: xcode-select --install）")

    if missing_tools:
        joined = "\n    * ".join(missing_tools)
        raise RuntimeError(f"前置环境缺少以下必要组件，安装后重新运行即可:\n    * {joined}")

    ffmpeg_ok = detect_local_ffmpeg()
    if ffmpeg_ok:
        print("  - ffmpeg: 已就绪（支持微信 WXGF/HEVC 高清图片与语音 MP3 实时转码）")
    else:
        print("  - ffmpeg: 未安装（建议执行 `brew install ffmpeg`，否则部分微信 WXGF 高清图与语音无法在线预览）")

    wechat_info = detect_macos_wechat_app(DEFAULT_WECHAT_APP_PATH)
    if wechat_info["installed"]:
        channel = "App Store 版" if wechat_info["is_app_store"] else "官网安装版"
        print(f"  - 本机微信: v{wechat_info['version']}（{channel}）")
        if not wechat_info["is_app_store"]:
            print("    提示: 建议在桌面微信「设置 → 通用」中关闭自动更新，防止静默大版本升级中断采集。")

    _step("2/5 准备身份补丁版 wx-cli 来源组件")
    if args.skip_wx_cli:
        print("  - 已按参数跳过 wx-cli 编译检查")
    elif not need_wx_build:
        print(f"  - 检测到已校验通过的 {manifest['version']} 二进制（跳过重复编译）: {wx_bin}")
    else:
        print(f"  - 正在拉取并编译固定补丁版 wx-cli ({manifest['version']})，首次编译约需 1~3 分钟，请稍候…")
        subprocess.run(
            [sys.executable, str(ROOT / "scripts/install-wx-cli.py"), "--transport", args.transport],
            cwd=ROOT,
            check=True,
        )
        print(f"  - wx-cli 编译与哈希校验完成: {wx_bin}")

    _step("3/5 构建前端工作台静态资源")
    if args.skip_frontend:
        print("  - 已按参数跳过前端构建")
    else:
        frontend_dir = ROOT / "frontend"
        lock_path = frontend_dir / "package-lock.json"
        npm_stamp_path = frontend_dir / "node_modules/.eu-desk-npm-lock.sha256"
        expected_npm_sha = hashlib.sha256(lock_path.read_bytes()).hexdigest() if lock_path.is_file() else ""

        need_npm_install = args.rebuild_frontend or not (frontend_dir / "node_modules").is_dir()
        if not need_npm_install and expected_npm_sha:
            current_sha = npm_stamp_path.read_text(encoding="utf-8").strip() if npm_stamp_path.is_file() else ""
            if current_sha != expected_npm_sha:
                need_npm_install = True

        if need_npm_install:
            print("  - 正在安装前端锁定依赖 (npm)…")
            install_cmd = ["npm", "--prefix", str(frontend_dir), "ci", "--engine-strict"]
            if not lock_path.is_file():
                install_cmd = ["npm", "--prefix", str(frontend_dir), "install"]
            subprocess.run(install_cmd, cwd=ROOT, check=True)
            if expected_npm_sha and (frontend_dir / "node_modules").is_dir():
                npm_stamp_path.write_text(expected_npm_sha + "\n", encoding="utf-8")
        else:
            print("  - 前端 node_modules 与锁文件一致（跳过重复 npm ci）")

        if _frontend_needs_build(frontend_dir, force=args.rebuild_frontend):
            print("  - 正在打包前端生产静态资源 (vite build)…")
            subprocess.run(["npm", "--prefix", str(frontend_dir), "run", "build"], cwd=ROOT, check=True)
            print(f"  - 前端生产包已输出至: {frontend_dir / 'dist'}")
        else:
            print(f"  - 前端生产包已是最新（跳过重复打包）: {frontend_dir / 'dist'}")

    _step("4/5 自动识别/绑定工作微信号与升级本地 SQLite 数据库")
    cfg_path = ROOT / ".local/config/source.json"
    probe_base_url = (args.source_url or "http://127.0.0.1:9100").strip()
    if cfg_path.is_file() and not args.source_url:
        try:
            raw_existing = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw_existing, dict) and raw_existing.get("base_url"):
                probe_base_url = str(raw_existing["base_url"]).strip()
        except (OSError, ValueError):
            pass

    resolved_account, resolved_name = resolve_account_for_deploy(
        cfg_path=cfg_path,
        account_arg=args.account,
        overwrite_account=bool(args.overwrite_account),
        auto_account=bool(args.auto_account),
        is_tty=bool(sys.stdin.isatty()),
        detector=lambda: detect_logged_in_wechat_account(wx_bin, base_url=probe_base_url),
    )

    if args.account and wx_bin.is_file():
        live_check = detect_logged_in_wechat_account(wx_bin, base_url=probe_base_url, timeout_seconds=2.5)
        if live_check and live_check.get("wxid") and live_check["wxid"] != resolved_account:
            live_label = (
                f"{live_check['name']} ({live_check['wxid']})"
                if live_check.get("name")
                else live_check["wxid"]
            )
            print(
                f"  [注意] 当前桌面登录的微信底层 ID 为 {live_label}，与传入的 --account ({resolved_account}) 不一致；\n"
                f"         若你误填了自定义微信号，请改用真实底层 ID: bash scripts/start-local.sh --account {live_check['wxid']}"
            )

    saved_cfg = ensure_source_config(
        cfg_path,
        account_id=resolved_account,
        base_url=args.source_url,
        overwrite_account=bool(args.overwrite_account or resolved_account),
    )
    bound_wxid = saved_cfg.get("expected_account_id")
    bound_display = (
        f"{resolved_name} ({bound_wxid})"
        if (bound_wxid and resolved_name)
        else (bound_wxid or "（未绑定，首次运行 start-local.sh 时将自动识别当前登录微信）")
    )
    print(f"  - 数据源配置: {cfg_path} (base_url={saved_cfg['base_url']}, account={bound_display})")

    settings = Settings.load()
    db_path, schema_ver = initialize_local_database(
        settings.data_dir,
        account_id=bound_wxid,
        display_name=resolved_name,
    )
    print(f"  - 本地数据库已就绪: {db_path} (Schema {schema_ver})")

    if args.run_tests:
        _step("5/5 执行全量前后端自动化回归测试")
        subprocess.run(
            [sys.executable, "-m", "pytest", "-q"],
            cwd=ROOT,
            env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
            check=True,
        )
        if not args.skip_frontend:
            subprocess.run(
                ["npm", "--prefix", str(ROOT / "frontend"), "run", "test:unit", "--", "--run"],
                cwd=ROOT,
                check=True,
            )
        print("  - 前后端测试全部通过！")
    else:
        _step("5/5 部署完成摘要")

    print(
        "\n============================================================\n"
        "半托头程CRM v1.0.1 本地版部署就绪！\n"
        f"  - 数据库版本 : Schema {schema_ver} ({db_path})\n"
        f"  - 绑定微信   : {bound_display}\n"
        "  - 一键启动   : bash scripts/start-local.sh\n"
        "  - 工作台地址 : http://127.0.0.1:8766\n"
        "============================================================",
        flush=True,
    )

    if args.start:
        os.execvp("bash", ["bash", str(ROOT / "scripts/start-local.sh")])
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"\n[部署中断] {exc}", file=sys.stderr)
        raise SystemExit(1)
