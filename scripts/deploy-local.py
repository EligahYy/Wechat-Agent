#!/usr/bin/env python3
"""Idempotent one-click deployment & environment initializer for EU Desk Local Edition (macOS)."""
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
import subprocess
import sys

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


def initialize_local_database(data_dir: Path) -> tuple[Path, int]:
    """Create or migrate local archive.sqlite3 smoothly to current SCHEMA_VERSION."""
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        row = conn.execute("SELECT version FROM schema_version WHERE singleton=1").fetchone()
        version = int(row[0]) if row else 0
    if version != SCHEMA_VERSION:
        raise RuntimeError(f"schema_migration_mismatch: expected {SCHEMA_VERSION}, got {version}")
    return db_path, version


def _step(title: str) -> None:
    print(f"\n==> {title}", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="EU Desk macOS 本地版一键部署与初始化工具")
    parser.add_argument("--account", help="绑定工作微信账号 ID（wxid_xxx）；若已配置 source.json 可省略")
    parser.add_argument("--overwrite-account", action="store_true", help="强制覆盖已有 source.json 中的绑定账号")
    parser.add_argument("--source-url", help="本机 wx-cli loopback 地址（默认 http://127.0.0.1:9100）")
    parser.add_argument("--transport", choices=("https", "ssh"), default="https", help="拉取 wx-cli 上游源码协议")
    parser.add_argument("--rebuild-wx-cli", action="store_true", help="强制重新编译补丁版 wx-cli")
    parser.add_argument("--skip-wx-cli", action="store_true", help="跳过 wx-cli 编译步骤（仅构建前后端与数据库）")
    parser.add_argument("--skip-frontend", action="store_true", help="跳过前端依赖安装与静态资源构建")
    parser.add_argument("--run-tests", action="store_true", help="部署完成后执行全量前后端自动化测试套件")
    parser.add_argument("--start", action="store_true", help="部署完成后立即调用 scripts/start-local.sh 启动服务")
    args = parser.parse_args(argv)

    _step("1/5 检查运行环境与媒体解码组件")
    sys_name = platform.system()
    print(f"  - 操作系统: {sys_name} ({platform.machine()})")
    print(f"  - Python: {sys.version.split()[0]} ({sys.executable})")

    if not args.skip_frontend:
        node_bin = shutil.which("node")
        npm_bin = shutil.which("npm")
        if not node_bin or not npm_bin:
            raise RuntimeError("未检测到 Node.js / npm，请先安装 Node.js >= 24.14.1（例如 brew install node）")
        raw_node = subprocess.check_output([node_bin, "--version"], text=True).strip()
        ok_node, norm_node = parse_and_check_node_version(raw_node)
        if not ok_node:
            raise RuntimeError(f"当前 Node.js 版本 ({raw_node}) 低于最低要求 24.14.1，请升级至 Node 24.14.1+")
        print(f"  - Node.js: v{norm_node} (满足 >= 24.14.1)")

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
    manifest_path = ROOT / "patches/wx-cli/manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    managed_dir = ROOT / ".local/tools/wx-cli" / manifest["version"]
    wx_bin = managed_dir / "bin/wx-cli"

    if args.skip_wx_cli:
        print("  - 已按参数跳过 wx-cli 编译检查")
    elif not args.rebuild_wx_cli and is_wx_cli_already_installed(managed_dir, manifest):
        print(f"  - 检测到已校验通过的 {manifest['version']} 二进制: {wx_bin}")
    else:
        if shutil.which("cargo") is None:
            raise RuntimeError(
                "首次编译 wx-cli 需要 Rust/Cargo 工具链，请先安装 Rust（https://rustup.rs 或 brew install rust）后重试"
            )
        print(f"  - 正在拉取并编译固定补丁版 wx-cli ({manifest['version']})…")
        subprocess.run(
            [sys.executable, str(ROOT / "scripts/install-wx-cli.py"), "--transport", args.transport],
            cwd=ROOT,
            check=True,
        )
        print(f"  - wx-cli 编译校验完成: {wx_bin}")

    _step("3/5 构建前端工作台静态资源")
    if args.skip_frontend:
        print("  - 已按参数跳过前端构建")
    else:
        frontend_dir = ROOT / "frontend"
        install_cmd = ["npm", "--prefix", str(frontend_dir), "ci", "--engine-strict"]
        if not (frontend_dir / "package-lock.json").is_file():
            install_cmd = ["npm", "--prefix", str(frontend_dir), "install"]
        subprocess.run(install_cmd, cwd=ROOT, check=True)
        subprocess.run(["npm", "--prefix", str(frontend_dir), "run", "build"], cwd=ROOT, check=True)
        print(f"  - 前端生产包已输出至: {frontend_dir / 'dist'}")

    _step("4/5 配置本机数据源与升级本地 SQLite 数据库")
    cfg_path = ROOT / ".local/config/source.json"
    account_arg = args.account
    if not account_arg and not cfg_path.is_file() and sys.stdin.isatty():
        try:
            entered = input("  ? 请输入要绑定的工作微信账号 ID（如 wxid_xxx，直接回车可稍后配置）: ").strip()
            if entered:
                account_arg = entered
        except EOFError:
            account_arg = None

    saved_cfg = ensure_source_config(
        cfg_path,
        account_id=account_arg,
        base_url=args.source_url,
        overwrite_account=bool(args.overwrite_account or account_arg),
    )
    bound_wxid = saved_cfg.get("expected_account_id") or "（待填写 expected_account_id）"
    print(f"  - 数据源配置: {cfg_path} (base_url={saved_cfg['base_url']}, account={bound_wxid})")

    settings = Settings.load()
    db_path, schema_ver = initialize_local_database(settings.data_dir)
    print(f"  - 本地数据库已就绪: {db_path} (Schema {schema_ver})")

    if args.run_tests:
        _step("5/5 执行全量前后端自动化回归测试")
        subprocess.run([sys.executable, "-m", "pytest", "-q"], cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT / "src")}, check=True)
        if not args.skip_frontend:
            subprocess.run(["npm", "--prefix", str(ROOT / "frontend"), "run", "test:unit", "--", "--run"], cwd=ROOT, check=True)
        print("  - 前后端测试全部通过！")
    else:
        _step("5/5 部署完成摘要")

    print(
        "\n============================================================\n"
        "EU Desk v1.0.0 本地版部署就绪！\n"
        f"  - 数据库版本 : Schema {schema_ver} ({db_path})\n"
        f"  - 数据源配置 : {cfg_path} -> {bound_wxid}\n"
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
