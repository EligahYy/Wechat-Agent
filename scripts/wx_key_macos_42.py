#!/usr/bin/env python3
"""macOS WeChat 4.1.7+ / 4.2.x+ version checker, wx-cli helper, and no-SIP LLDB key bootstrap."""
from __future__ import annotations

import argparse
import errno
import hashlib
import hmac
import json
import os
from pathlib import Path
import plistlib
import re
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from typing import Callable

_ORIG_SUBPROCESS_RUN = subprocess.run
_ORIG_SUBPROCESS_POPEN = subprocess.Popen
DEFAULT_WECHAT_APP = Path("/Applications/WeChat.app")
DEFAULT_LLDB_SCRIPT = Path(__file__).resolve().with_name("wx_lldb_capture.py")

PAGE_SIZE = 4096
SALT_SIZE = 16
RAW_KEY_SIZE = 32
PBKDF2_ROUNDS = 256000
HMAC_SIZE = 64
SQLITE_HEADER = b"SQLite format 3\x00"
WAL_HEADER_SIZE = 32
WAL_FRAME_HEADER_SIZE = 24
WAL_MAGIC_LE = 0x377F0682
WAL_MAGIC_BE = 0x377F0683

_VER_NUM_RE = re.compile(r"\d+")
_HEX_SECRET_RE = re.compile(r"\b[0-9a-fA-F]{32,128}\b")
_SKIP_ACCOUNT_DIRS = frozenset({"all_users", "backup", "WMPF", "config", "lock"})
_PRIORITY_DB_NAMES = (
    "session.db",
    "contact.db",
    "message_0.db",
    "micro_msg.db",
)


class DatabaseCandidate:
    __slots__ = ("account", "path", "relative_path", "salt", "page1", "source", "size_bytes")

    def __init__(
        self,
        account: str,
        path: Path,
        relative_path: str,
        salt: str,
        page1: bytes,
        source: str,
        size_bytes: int,
    ) -> None:
        self.account = account
        self.path = path
        self.relative_path = relative_path
        self.salt = salt
        self.page1 = page1
        self.source = source
        self.size_bytes = size_bytes


def resolve_wechat_app_path(app_path: Path | None = None) -> Path:
    """Resolve installed WeChat.app across /Applications and ~/Applications (English & Chinese bundle names)."""
    if app_path is not None and Path(app_path) != DEFAULT_WECHAT_APP:
        return Path(app_path)
    home = Path.home()
    candidates = (
        DEFAULT_WECHAT_APP,
        Path("/Applications/微信.app"),
        home / "Applications" / "WeChat.app",
        home / "Applications" / "微信.app",
    )
    first_existing: Path | None = None
    for cand in candidates:
        if cand.is_dir():
            if first_existing is None:
                first_existing = cand
            if not (cand / "Contents" / "_MASReceipt" / "receipt").is_file():
                return cand
    return first_existing or DEFAULT_WECHAT_APP


def iter_xwechat_roots(db_root: Path | None = None) -> list[Path]:
    """Return candidate xwechat_files root directories on macOS."""
    if db_root is not None:
        return [Path(db_root)]
    home = Path.home()
    return [
        home / "Library" / "Containers" / "com.tencent.xinWeChat" / "Data" / "Documents" / "xwechat_files",
        home / "Library" / "Application Support" / "com.tencent.xinWeChat" / "xwechat_files",
        home / "Documents" / "xwechat_files",
    ]


def _read_tty_confirm(prompt: str) -> str:
    """Read confirmation from stdin if interactive, otherwise from controlling /dev/tty when piped."""
    if sys.stdin is not None and sys.stdin.isatty():
        try:
            return input(prompt).strip().lower()
        except EOFError:
            return ""
    try:
        with open("/dev/tty", "w", encoding="utf-8") as tty_out, open("/dev/tty", "r", encoding="utf-8") as tty_in:
            tty_out.write(prompt)
            tty_out.flush()
            return tty_in.readline().strip().lower()
    except OSError:
        return ""


def _sanitize_diag_line(line: str) -> str:
    clean = (line or "").strip()
    if not clean or "WXKEY|" in clean:
        return ""
    return _HEX_SECRET_RE.sub("<redacted_hex>", clean)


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
    resolved = resolve_wechat_app_path(app_path)
    plist_path = Path(resolved) / "Contents" / "Info.plist"
    if not plist_path.is_file():
        return {"installed": False, "version": "", "supported": False, "is_app_store": False}
    version = ""
    executable = "WeChat"
    try:
        with plist_path.open("rb") as fp:
            info = plistlib.load(fp)
        if isinstance(info, dict):
            version = str(info.get("CFBundleShortVersionString") or info.get("CFBundleVersion") or "").strip()
            executable = str(info.get("CFBundleExecutable") or "WeChat").strip() or "WeChat"
    except Exception:
        version = ""
    is_mas = (Path(resolved) / "Contents" / "_MASReceipt" / "receipt").is_file()
    return {
        "installed": True,
        "app_path": str(resolved),
        "executable": executable,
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


def _wal_checksum(data: bytes, s1: int, s2: int, big_endian: bool) -> tuple[int, int]:
    fmt = ">II" if big_endian else "<II"
    for offset in range(0, len(data), 8):
        w0, w1 = struct.unpack_from(fmt, data, offset)
        s1 = (s1 + w0 + s2) & 0xFFFFFFFF
        s2 = (s2 + w1 + s1) & 0xFFFFFFFF
    return s1, s2


def read_wal_page_one(wal_path: Path) -> bytes | None:
    """Return the latest committed page-1 bytes from a SQLite WAL file after verifying epoch salts & checksums."""
    try:
        wal_size = wal_path.stat().st_size
    except FileNotFoundError:
        return None
    if wal_size < WAL_HEADER_SIZE + WAL_FRAME_HEADER_SIZE + PAGE_SIZE:
        return None

    with wal_path.open("rb") as fp:
        header = fp.read(WAL_HEADER_SIZE)
        if len(header) != WAL_HEADER_SIZE:
            return None
        magic, _fmt, page_size, _ckpt, salt1, salt2, hdr_ck1, hdr_ck2 = struct.unpack(">IIIIIIII", header)
        if magic == WAL_MAGIC_BE:
            big_endian = True
        elif magic == WAL_MAGIC_LE:
            big_endian = False
        else:
            return None
        if page_size != PAGE_SIZE:
            return None

        s1, s2 = _wal_checksum(header[:24], 0, 0, big_endian)
        if (s1, s2) != (hdr_ck1, hdr_ck2):
            return None

        pending_page1: bytes | None = None
        committed_page1: bytes | None = None
        while True:
            frame_hdr = fp.read(WAL_FRAME_HEADER_SIZE)
            if len(frame_hdr) < WAL_FRAME_HEADER_SIZE:
                break
            frame_data = fp.read(PAGE_SIZE)
            if len(frame_data) < PAGE_SIZE:
                break
            pgno, db_size, fsalt1, fsalt2, fck1, fck2 = struct.unpack(">IIIIII", frame_hdr)
            if pgno == 0 or (fsalt1, fsalt2) != (salt1, salt2):
                break
            s1, s2 = _wal_checksum(frame_hdr[:8], s1, s2, big_endian)
            s1, s2 = _wal_checksum(frame_data, s1, s2, big_endian)
            if (s1, s2) != (fck1, fck2):
                break
            if pgno == 1:
                pending_page1 = frame_data
            if db_size > 0 and pending_page1 is not None:
                committed_page1 = pending_page1
        return committed_page1


def _is_encrypted_page1(page1: bytes) -> bool:
    return (
        len(page1) == PAGE_SIZE
        and not page1.startswith(SQLITE_HEADER)
        and any(b != 0 for b in page1[:SALT_SIZE])
    )


def inspect_wechat_db_access(db_root: Path | None = None) -> dict[str, object]:
    """Scan local WeChat DB directories while strictly distinguishing TCC EPERM/EACCES from missing DBs."""
    candidates: list[DatabaseCandidate] = []
    access_errors: list[dict[str, object]] = []
    account_dirs_seen: list[str] = []

    def _record_os_error(target: Path, exc: OSError) -> None:
        if exc.errno in (errno.EPERM, errno.EACCES):
            access_errors.append(
                {
                    "path": str(target),
                    "errno": exc.errno,
                    "message": exc.strerror or type(exc).__name__,
                }
            )

    for root in iter_xwechat_roots(db_root):
        try:
            entries = sorted(root.iterdir())
        except FileNotFoundError:
            if db_root is None:
                container_docs = root.parent
                try:
                    if container_docs.exists():
                        list(container_docs.iterdir())
                except OSError as exc:
                    _record_os_error(container_docs, exc)
            continue
        except OSError as exc:
            _record_os_error(root, exc)
            continue

        for account_dir in entries:
            if account_dir.name.startswith(".") or account_dir.name in _SKIP_ACCOUNT_DIRS:
                continue
            try:
                if account_dir.is_symlink() or not account_dir.is_dir():
                    continue
                db_storage = account_dir / "db_storage"
                if not db_storage.is_dir():
                    continue
            except OSError as exc:
                _record_os_error(account_dir, exc)
                continue

            account_dirs_seen.append(account_dir.name)

            def _on_walk_error(exc: OSError) -> None:
                _record_os_error(Path(exc.filename or db_storage), exc)

            for dirpath, dirnames, filenames in os.walk(db_storage, followlinks=False, onerror=_on_walk_error):
                dp = Path(dirpath)
                dirnames[:] = sorted(d for d in dirnames if not (dp / d).is_symlink())
                for name in sorted(filenames):
                    if not name.endswith(".db"):
                        continue
                    db_path = dp / name
                    try:
                        if db_path.is_symlink():
                            continue
                        size_bytes = db_path.stat().st_size
                        page1 = b""
                        source = "main"
                        if size_bytes >= PAGE_SIZE:
                            with db_path.open("rb") as fp:
                                page1 = fp.read(PAGE_SIZE)
                        else:
                            source = "wal_too_small"
                    except OSError as exc:
                        _record_os_error(db_path, exc)
                        continue

                    if len(page1) == PAGE_SIZE and page1.startswith(SQLITE_HEADER):
                        continue

                    if not _is_encrypted_page1(page1):
                        try:
                            wal_page1 = read_wal_page_one(Path(f"{db_path}-wal"))
                        except OSError as exc:
                            _record_os_error(Path(f"{db_path}-wal"), exc)
                            continue
                        if wal_page1 is not None and _is_encrypted_page1(wal_page1):
                            page1 = wal_page1
                            source = "wal" if source == "main" else source
                        else:
                            continue

                    rel = db_path.relative_to(db_storage).as_posix()
                    candidates.append(
                        DatabaseCandidate(
                            account=account_dir.name,
                            path=db_path,
                            relative_path=rel,
                            salt=page1[:SALT_SIZE].hex(),
                            page1=page1,
                            source=source,
                            size_bytes=size_bytes,
                        )
                    )

    def _sort_key(c: DatabaseCandidate) -> tuple[int, int, str]:
        name = c.path.name
        try:
            prio = _PRIORITY_DB_NAMES.index(name)
        except ValueError:
            prio = len(_PRIORITY_DB_NAMES)
        return (prio, 0 if c.source == "main" else 1, c.relative_path)

    candidates.sort(key=_sort_key)

    if access_errors and not candidates:
        status = "tcc_denied"
    elif candidates:
        status = "ok"
    else:
        status = "no_db_candidates"

    return {
        "status": status,
        "candidates": candidates,
        "account_dirs": account_dirs_seen,
        "access_errors": access_errors,
    }


def discover_wechat_db_candidates(db_root: Path | None = None) -> list[DatabaseCandidate]:
    """Return encrypted SQLCipher DB page-1 candidates across local WeChat storage directories."""
    report = inspect_wechat_db_access(db_root)
    return list(report["candidates"])  # type: ignore[arg-type]


def resolve_wx_cli_account_id(wxid: str = "", *, db_root: Path | None = None) -> str:
    """Resolve the exact `<account_id>` directory name expected by `wx-cli key set <account_id> <hex_key>`."""
    requested = (wxid or "").strip()
    discovered: list[str] = []
    for root in iter_xwechat_roots(db_root):
        try:
            if not root.is_dir():
                continue
            for child in sorted(root.iterdir()):
                if child.name.startswith(".") or child.name in _SKIP_ACCOUNT_DIRS or child.is_symlink():
                    continue
                if child.is_dir() and ((child / "db_storage").is_dir() or child.name.startswith("wxid_")):
                    if child.name not in discovered:
                        discovered.append(child.name)
        except OSError:
            continue

    if requested:
        if requested in discovered:
            return requested
        prefix_matches = [name for name in discovered if name.startswith(f"{requested}_")]
        if len(prefix_matches) == 1:
            return prefix_matches[0]
        return requested

    if len(discovered) == 1:
        return discovered[0]
    return ""


def validate_raw_key(raw_key: bytes, page1: bytes) -> bool:
    """Verify a 32-byte WeChat SQLCipher raw key against page 1 via PBKDF2-HMAC-SHA512 + HMAC-SHA512."""
    if len(raw_key) != RAW_KEY_SIZE or len(page1) != PAGE_SIZE:
        return False
    salt = page1[:SALT_SIZE]
    enc_key = hashlib.pbkdf2_hmac("sha512", raw_key, salt, PBKDF2_ROUNDS, dklen=32)
    mac_salt = bytes(b ^ 0x3A for b in salt)
    mac_key = hashlib.pbkdf2_hmac("sha512", enc_key, mac_salt, 2, dklen=32)
    mac_data = page1[SALT_SIZE : PAGE_SIZE - HMAC_SIZE] + struct.pack("<I", 1)
    expected_hmac = hmac.new(mac_key, mac_data, hashlib.sha512).digest()
    actual_hmac = page1[-HMAC_SIZE:]
    return hmac.compare_digest(expected_hmac, actual_hmac)


def parse_capture_line(line: str) -> tuple[int, int, bytes, str] | None:
    """Parse `WXKEY|<count>|<rounds>|<pwd_hex>|<salt_hex>` emitted by wx_lldb_capture.py."""
    stripped = (line or "").strip()
    if not stripped.startswith("WXKEY|"):
        return None
    parts = stripped.split("|")
    if len(parts) != 5:
        return None
    try:
        count = int(parts[1])
        rounds = int(parts[2])
        raw_key = bytes.fromhex(parts[3])
        salt_hex = parts[4].strip().lower()
    except ValueError:
        return None
    if len(raw_key) != RAW_KEY_SIZE or len(salt_hex) != SALT_SIZE * 2:
        return None
    return (count, rounds, raw_key, salt_hex)


def parse_capture_error(line: str) -> str | None:
    stripped = (line or "").strip()
    if not stripped.startswith("WXERR|"):
        return None
    return stripped


_TEAM_BOUND_PLIST_KEYS = frozenset(
    {
        "com.apple.application-identifier",
        "keychain-access-groups",
        "aps-environment",
    }
)


def build_local_bundle_entitlements(raw_plist: bytes | str | None) -> dict[str, object]:
    """Filter team-bound keys from extracted bundle plist and enable local debug/library-load flags."""
    parsed: dict[str, object] = {}
    if raw_plist:
        raw_bytes = raw_plist.encode("utf-8", errors="ignore") if isinstance(raw_plist, str) else raw_plist
        idx = raw_bytes.find(b"<?xml")
        if idx >= 0:
            try:
                loaded = plistlib.loads(raw_bytes[idx:])
                if isinstance(loaded, dict):
                    parsed = dict(loaded)
            except Exception:
                parsed = {}
    cleaned: dict[str, object] = {}
    for k, v in parsed.items():
        ks = str(k)
        if ks in _TEAM_BOUND_PLIST_KEYS or ks.startswith("com.apple.developer."):
            continue
        cleaned[ks] = v
    cleaned["com.apple.security.get-task-allow"] = True
    cleaned["com.apple.security.cs.disable-library-validation"] = True
    cleaned["com.apple.security.cs.allow-jit"] = True
    cleaned["com.apple.security.cs.allow-unsigned-executable-memory"] = True
    return cleaned


def _refresh_bundle_executable_inode(
    app: Path,
    executable_name: str,
    sudo_prefix: list[str],
    runner: Callable[..., subprocess.CompletedProcess],
) -> None:
    exe_path = app / "Contents" / "MacOS" / executable_name
    if not exe_path.is_file():
        return
    tmp_exe = app / "Contents" / "MacOS" / f".{executable_name}.resign_tmp"
    try:
        shutil.copy2(exe_path, tmp_exe)
        os.replace(tmp_exe, exe_path)
        return
    except OSError:
        try:
            tmp_exe.unlink(missing_ok=True)
        except OSError:
            pass
    cp_res = runner([*sudo_prefix, "cp", "-p", str(exe_path), str(tmp_exe)], capture_output=True, text=True, check=False)
    if cp_res.returncode == 0:
        runner([*sudo_prefix, "mv", "-f", str(tmp_exe), str(exe_path)], capture_output=True, text=True, check=False)


def _stash_embedded_provision_profile(
    app: Path,
    sudo_prefix: list[str],
    runner: Callable[..., subprocess.CompletedProcess],
) -> None:
    prov = app / "Contents" / "embedded.provisionprofile"
    bak = app / "Contents" / ".embedded.provisionprofile.bak"
    if not prov.is_file():
        return
    try:
        os.replace(prov, bak)
        return
    except OSError:
        pass
    runner([*sudo_prefix, "mv", "-f", str(prov), str(bak)], capture_output=True, text=True, check=False)



def _heal_adhoc_damaged_nested_bundles(
    app: Path,
    sudo_prefix: list[str],
    runner: Callable[..., subprocess.CompletedProcess],
) -> None:
    """Repair only nested .app/.xpc helpers that were previously damaged by an old `--deep` ad-hoc run,
    leaving official Apple/Tencent Developer-ID-signed helpers untouched.
    """
    contents = app / "Contents"
    if not contents.is_dir():
        return
    nested: list[Path] = []
    for ext in ("*.app", "*.xpc"):
        for item in contents.rglob(ext):
            if item.is_dir() and not item.is_symlink():
                nested.append(item)
    # Deepest nested bundles first
    nested.sort(key=lambda x: len(x.parts), reverse=True)
    for sub in nested:
        dv = runner(["codesign", "-dv", "--verbose=4", str(sub)], capture_output=True, text=True, check=False)
        dv_out = f"{dv.stdout or ''}\n{dv.stderr or ''}"
        if "Signature=adhoc" not in dv_out:
            continue
        ent_d = runner(["codesign", "-d", "--entitlements", "-", "--xml", str(sub)], capture_output=True, text=True, check=False)
        ent_raw = f"{ent_d.stdout or ''}\n{ent_d.stderr or ''}"
        if "com.apple.developer." not in ent_raw and "com.apple.application-identifier" not in ent_raw:
            continue
        clean_sub_ent = build_local_bundle_entitlements(ent_raw)
        sub_info = detect_installed_wechat(sub)
        _stash_embedded_provision_profile(sub, sudo_prefix, runner)
        _refresh_bundle_executable_inode(sub, str(sub_info.get("executable") or sub.stem), sudo_prefix, runner)
        tmp_d = Path(tempfile.mkdtemp(prefix="wx_sub_ent_"))
        tmp_d.chmod(0o755)
        tmp_p = tmp_d / "sub_ent.plist"
        tmp_p.write_bytes(plistlib.dumps(clean_sub_ent))
        tmp_p.chmod(0o644)
        try:
            runner(
                [*sudo_prefix, "codesign", "--force", "--sign", "-", "--entitlements", str(tmp_p), str(sub)],
                capture_output=True,
                text=True,
                check=False,
            )
        finally:
            shutil.rmtree(tmp_d, ignore_errors=True)


def _current_process_has_developer_group() -> bool:
    if sys.platform != "darwin":
        return True
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return True
    try:
        import grp

        dev_gid = grp.getgrnam("_developer").gr_gid
        return dev_gid in set(os.getgroups())
    except Exception:
        return True


def _refresh_sudo_ticket_interactive() -> bool:
    if sys.platform != "darwin":
        return True
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return True
    try:
        with open("/dev/tty", "r+", encoding="utf-8") as tty_fp:
            print("准备挂载调试器提取微信数据库密钥，若提示 Password: 请输入 Mac 锁屏密码...")
            res = subprocess.run(["sudo", "-v"], stdin=tty_fp, stdout=tty_fp, stderr=tty_fp, check=False)
            return res.returncode == 0
    except OSError:
        return False


def _default_wait_for_debugger_ready(
    proc: subprocess.Popen,
    *,
    timeout: float = 12.0,
    startup_delay: float = 0.0,
) -> bool:
    if sys.platform != "darwin" or not isinstance(proc, _ORIG_SUBPROCESS_POPEN):
        if startup_delay > 0:
            time.sleep(startup_delay)
        return proc.poll() is None
    deadline = time.monotonic() + max(2.0, float(timeout))
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        chk = subprocess.run(
            ["pgrep", "-f", "debugserver.*WeChat"],
            capture_output=True,
            text=True,
            check=False,
        )
        if chk.returncode == 0 and (chk.stdout or "").strip():
            time.sleep(0.3)
            return proc.poll() is None
        time.sleep(0.2)
    return proc.poll() is None


def detect_active_running_wechat_account(db_root: Path | None = None) -> str:
    """Return the `xwechat_files/<account_dir>` currently held open by a running WeChat process on macOS."""
    if sys.platform != "darwin":
        return ""
    try:
        res = subprocess.run(
            ["lsof", "-a", "-c", "WeChat", "-Fn"],
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
        )
    except Exception:
        return ""
    if res.returncode != 0 or not res.stdout:
        return ""
    roots = [str(r) for r in iter_xwechat_roots(db_root)]
    matched_dirs: dict[str, Path] = {}
    for raw_line in res.stdout.splitlines():
        if not raw_line.startswith("n"):
            continue
        fpath = raw_line[1:].strip()
        for r_str in roots:
            prefix = r_str.rstrip("/") + "/"
            if fpath.startswith(prefix):
                rest = fpath[len(prefix) :]
                acc_name = rest.split("/", 1)[0].strip()
                if acc_name and acc_name not in _SKIP_ACCOUNT_DIRS and not acc_name.startswith("."):
                    matched_dirs.setdefault(acc_name, Path(r_str) / acc_name)
    if not matched_dirs:
        return ""
    if len(matched_dirs) == 1:
        return next(iter(matched_dirs.keys()))

    def _dir_mtime(item: tuple[str, Path]) -> float:
        _name, apath = item
        for rel in ("db_storage/session/session.db-wal", "db_storage/session/session.db", "db_storage"):
            cand = apath / rel
            try:
                if cand.exists():
                    return cand.stat().st_mtime
            except OSError:
                continue
        return 0.0

    best_name, _ = max(matched_dirs.items(), key=_dir_mtime)
    return best_name


def parse_keyed_wx_cli_accounts(key_list_stdout: str) -> set[str]:
    keyed: set[str] = set()
    for line in (key_list_stdout or "").splitlines():
        stripped = line.strip()
        if "raw=yes" not in stripped:
            continue
        first_tok = stripped.split()[0] if stripped.split() else ""
        if first_tok:
            keyed.add(first_tok)
    return keyed


def check_wechat_signature(
    app_path: Path = DEFAULT_WECHAT_APP,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> dict[str, object]:
    """Inspect WeChat.app signature to determine whether LLDB can attach without disabling SIP."""
    app = resolve_wechat_app_path(app_path)
    if not app.is_dir():
        return {"exists": False, "is_adhoc": False, "has_hardened_runtime": False, "ready_for_lldb": False}
    res = runner(
        ["codesign", "-dv", "--verbose=4", str(app)],
        capture_output=True,
        text=True,
        check=False,
    )
    output = f"{res.stdout or ''}\n{res.stderr or ''}"
    is_adhoc = "Signature=adhoc" in output
    has_runtime = False
    for line in output.splitlines():
        stripped = line.strip()
        if stripped.startswith("Executable="):
            continue
        if (stripped.startswith("CodeDirectory ") or stripped.startswith("Runtime Version=")) and re.search(
            r"\bruntime\b", stripped, flags=re.IGNORECASE
        ):
            has_runtime = True
            break
    return {
        "exists": True,
        "is_adhoc": is_adhoc,
        "has_hardened_runtime": has_runtime,
        "ready_for_lldb": is_adhoc and not has_runtime,
    }


def _resolve_console_user() -> tuple[str, str]:
    sudo_user = os.environ.get("SUDO_USER", "").strip()
    sudo_uid = os.environ.get("SUDO_UID", "").strip()
    if sudo_user and sudo_uid:
        return (sudo_user, sudo_uid)
    user = os.environ.get("USER", "").strip() or os.environ.get("LOGNAME", "").strip()
    return (user, str(os.getuid()) if hasattr(os, "getuid") else "")


def quit_wechat_gracefully(
    timeout: float = 20.0,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> bool:
    """Ask macOS WeChat to activate & quit cleanly via AppleScript (never killall) and wait until it exits."""
    initial = runner(
        ["pgrep", "-x", "WeChat"],
        capture_output=True,
        text=True,
        check=False,
    )
    if initial.returncode != 0:
        return True

    runner(
        [
            "osascript",
            "-e",
            'tell application "WeChat" to activate',
            "-e",
            'tell application "WeChat" to quit',
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        check = runner(
            ["pgrep", "-x", "WeChat"],
            capture_output=True,
            text=True,
            check=False,
        )
        if check.returncode != 0:
            if sys.platform == "darwin":
                helper_chk = runner(
                    ["pgrep", "-f", "/WeChat.app/Contents/"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if helper_chk.returncode == 0 and (helper_chk.stdout or "").strip():
                    time.sleep(0.4)
                    continue
            return True
        time.sleep(0.4)
    return False


def open_wechat_for_console_user(
    app_path: Path = DEFAULT_WECHAT_APP,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> subprocess.CompletedProcess:
    app_str = str(resolve_wechat_app_path(app_path))
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        console_user, console_uid = _resolve_console_user()
        if console_user and console_uid:
            return runner(
                ["launchctl", "asuser", console_uid, "sudo", "-u", console_user, "/usr/bin/open", app_str],
                capture_output=True,
                text=True,
                check=False,
            )
    return runner(["/usr/bin/open", app_str], capture_output=True, text=True, check=False)


def prepare_wechat_for_lldb(
    app_path: Path = DEFAULT_WECHAT_APP,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    interactive: bool = True,
) -> dict[str, object]:
    """One-time prep: clear xattr & ad-hoc re-sign WeChat.app so LLDB attaches with SIP enabled."""
    app = resolve_wechat_app_path(app_path)
    info = detect_installed_wechat(app)
    if not info.get("installed"):
        return {"ok": False, "status": "not_installed", "message": f"未找到桌面微信 ({app})，请先从 https://mac.weixin.qq.com 安装。"}
    if info.get("is_app_store"):
        return {
            "ok": False,
            "status": "app_store_unsupported",
            "message": "检测到 Mac App Store 版微信，请改用微信官网独立版 (https://mac.weixin.qq.com) 后重试；切勿关闭 SIP。",
        }
    if not info.get("supported"):
        return {
            "ok": False,
            "status": "unsupported_version",
            "message": f"当前微信版本 ({info.get('version') or '未知'}) 低于 4.1.7，请先从微信官网升级至 4.1.7+ / 4.2.x+。",
        }

    lldb_check = runner(["xcrun", "--find", "lldb"], capture_output=True, text=True, check=False)
    if lldb_check.returncode != 0:
        return {
            "ok": False,
            "status": "lldb_missing",
            "message": "缺少 Xcode Command Line Tools (lldb)，请先执行 xcode-select --install。",
        }

    sig = check_wechat_signature(app, runner=runner)
    if sig.get("ready_for_lldb"):
        verify_existing = runner(
            ["codesign", "--verify", "--strict", "--verbose=2", str(app)],
            capture_output=True,
            text=True,
            check=False,
        )
        if verify_existing.returncode == 0:
            ent_chk = runner(
                ["codesign", "-d", "--entitlements", "-", "--xml", str(app)],
                capture_output=True,
                text=True,
                check=False,
            )
            ent_out = f"{ent_chk.stdout or ''}\n{ent_chk.stderr or ''}"
            has_stale_team_ent = (
                "com.apple.developer.team-identifier" in ent_out
                or "com.apple.security.get-task-allow" not in ent_out
            )
            if not has_stale_team_ent:
                return {"ok": True, "status": "already_ready", "signature": sig}

    if interactive:
        print("准备执行一次性微信本机调试准备（全程保持 SIP 开启，不修改任何聊天记录）：")
        print(f"  - 目标应用: {app} (v{info.get('version')})")
        print("  - 操作内容: 正常退出微信 -> 开启 DevToolsSecurity -> 清理扩展属性并做保留 entitlements 的 ad-hoc 重签名")
        ans = _read_tty_confirm("请输入 y 并按回车继续（输入其他键取消）[y/N]: ")
        if ans not in ("y", "yes"):
            return {"ok": False, "status": "cancelled", "message": "已取消微信本机重签名准备。"}

    if not quit_wechat_gracefully(runner=runner):
        return {
            "ok": False,
            "status": "wechat_still_running",
            "message": "微信未能正常退出（可能存在未完成的迁移/弹窗）。请切到微信按 Command+Q 确认退出后重试；为保护数据库未强制结束进程。",
        }

    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    sudo_prefix = [] if is_root else ["sudo"]
    if not is_root and interactive:
        print("接下来若提示 Password:，请输入本机 Mac 开机锁屏密码（输入时屏幕不显示星号，输完按回车即可）...")

    dev_res = runner([*sudo_prefix, "DevToolsSecurity", "-enable"], capture_output=True, text=True, check=False)
    if dev_res.returncode != 0:
        detail = (dev_res.stderr or dev_res.stdout or "").strip()
        return {
            "ok": False,
            "status": "devtools_security_failed",
            "message": f"开启 DevToolsSecurity 失败: {detail or 'sudo 授权未通过'}",
        }

    console_user, _ = _resolve_console_user()
    if console_user:
        grp = runner(
            ["dscl", ".", "-read", "/Groups/_developer", "GroupMembership"],
            capture_output=True,
            text=True,
            check=False,
        )
        members = set((grp.stdout or "").split())
        if console_user not in members:
            runner(
                [*sudo_prefix, "dscl", ".", "append", "/Groups/_developer", "GroupMembership", console_user],
                capture_output=True,
                text=True,
                check=False,
            )

    # Clear FinderInfo / quarantine extended attributes dragged from DMG so codesign never fails with detritus error.
    runner([*sudo_prefix, "xattr", "-cr", str(app)], capture_output=True, text=True, check=False)

    _heal_adhoc_damaged_nested_bundles(app, sudo_prefix, runner)

    ent_dump = runner(
        ["codesign", "-d", "--entitlements", "-", "--xml", str(app)],
        capture_output=True,
        text=True,
        check=False,
    )
    raw_ent_xml = f"{ent_dump.stdout or ''}\n{ent_dump.stderr or ''}" if ent_dump.returncode == 0 else ""
    clean_ent = build_local_bundle_entitlements(raw_ent_xml)

    _stash_embedded_provision_profile(app, sudo_prefix, runner)
    _refresh_bundle_executable_inode(app, str(info.get("executable") or "WeChat"), sudo_prefix, runner)

    ent_tmp_dir = Path(tempfile.mkdtemp(prefix="wx_ent_"))
    ent_tmp_dir.chmod(0o755)
    ent_plist_path = ent_tmp_dir / "wechat_local_entitlements.plist"
    ent_plist_path.write_bytes(plistlib.dumps(clean_ent))
    ent_plist_path.chmod(0o644)
    try:
        sign_res = runner(
            [
                *sudo_prefix,
                "codesign",
                "--force",
                "--sign",
                "-",
                "--entitlements",
                str(ent_plist_path),
                str(app),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        shutil.rmtree(ent_tmp_dir, ignore_errors=True)
    if sign_res.returncode != 0:
        sign_err = (sign_res.stderr or sign_res.stdout or "").strip()
        if "Operation not permitted" in sign_err:
            if sys.platform == "darwin" and runner is _ORIG_SUBPROCESS_RUN:
                runner(
                    ["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_AppBundles"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
            return {
                "ok": False,
                "status": "app_management_denied",
                "message": (
                    f"macOS「App 管理」隐私权限拦截了对 {app} 的重签名（Operation not permitted）。"
                    "请改用系统自带「终端 (Terminal.app)」并在「系统设置 -> 隐私与安全性 -> App 管理」勾选终端，重开终端后重试。"
                ),
            }
        return {
            "ok": False,
            "status": "codesign_failed",
            "message": f"微信重签名失败: {sign_err or f'exit {sign_res.returncode}'}",
        }

    verify = runner(
        ["codesign", "--verify", "--strict", "--verbose=2", str(app)],
        capture_output=True,
        text=True,
        check=False,
    )
    if verify.returncode != 0:
        return {
            "ok": False,
            "status": "verify_failed",
            "message": f"重签名完整性校验未通过: {(verify.stderr or verify.stdout).strip()}",
        }
    final_sig = check_wechat_signature(app, runner=runner)
    if not final_sig.get("ready_for_lldb"):
        return {
            "ok": False,
            "status": "signature_not_ready",
            "message": "重签名完成但 Hardened Runtime 仍未移除；请重新安装微信官网独立版后重试，不要关闭 SIP。",
            "signature": final_sig,
        }
    return {"ok": True, "status": "prepared", "signature": final_sig}


def _detach_lldb(proc: subprocess.Popen, *, stop_file: Path | None = None, target_stopped: bool = True) -> bool:
    if stop_file is not None:
        try:
            stop_file.write_text("1\n", encoding="utf-8")
        except OSError:
            pass
    if proc.poll() is not None:
        return proc.returncode == 0
    cmds = "process detach\nquit\n" if target_stopped else "process interrupt\nprocess detach\nquit\n"
    try:
        if proc.stdin and not proc.stdin.closed:
            proc.stdin.write(cmds)
            proc.stdin.flush()
    except OSError:
        pass
    try:
        proc.wait(timeout=8)
        return True
    except subprocess.TimeoutExpired:
        try:
            proc.terminate()
            proc.wait(timeout=4)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        return False


def _run_single_lldb_capture_attempt(
    *,
    use_sudo_lldb: bool,
    by_salt: dict[str, list[DatabaseCandidate]],
    db_root: Path | None,
    resolved_app: Path,
    script_path: Path,
    timeout: float,
    lldb_startup_delay: float,
    popen_fn: Callable[..., subprocess.Popen],
    wait_debugger_fn: Callable[..., bool],
    launch_fn: Callable[[Path], object],
    quit_fn: Callable[[], bool],
) -> dict[str, object]:
    if not quit_fn():
        return {
            "ok": False,
            "status": "wechat_still_running",
            "saw_wxready": False,
            "diagnostics": [],
            "message": "微信未能正常退出，请先在微信按 Command+Q 退出后重试（为保护数据库未强制结束进程）。",
        }

    ctl_dir = Path(tempfile.mkdtemp(prefix="wx_lldb_ctl_"))
    if use_sudo_lldb:
        ctl_dir.chmod(0o755)
    cand_json_path = ctl_dir / "candidates.json"
    stop_file = ctl_dir / "stop.flag"

    serialized_cands = []
    for bucket in by_salt.values():
        for c in bucket:
            serialized_cands.append(
                {
                    "account": c.account,
                    "salt": c.salt.lower(),
                    "page1_hex": c.page1.hex(),
                }
            )
    cand_json_path.write_text(json.dumps(serialized_cands), encoding="utf-8")
    cand_json_path.chmod(0o644 if use_sudo_lldb else 0o600)

    env = os.environ.copy()
    env["WECHAT_AGENT_EXPECTED_SALTS"] = ",".join(sorted(by_salt.keys()))
    env["WECHAT_AGENT_CANDIDATES_FILE"] = str(cand_json_path)
    env["WECHAT_AGENT_STOP_FILE"] = str(stop_file)
    env["WECHAT_AGENT_CAPTURE_TIMEOUT"] = str(int(max(15.0, float(timeout))))

    lldb_prefix = ["sudo", "/usr/bin/lldb"] if use_sudo_lldb else ["/usr/bin/lldb"]
    cmd = [
        *lldb_prefix,
        "-w",
        "-n",
        "WeChat",
        "-o",
        f'command script import "{script_path}"',
        "-o",
        "capture_keys",
        "-o",
        "quit",
    ]

    proc = popen_fn(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        env=env,
    )

    saw_wxready = False
    target_stopped = False
    matched_key_hex = ""
    matched_cand: DatabaseCandidate | None = None
    last_error = ""
    pending_keys: list[tuple[bytes, str]] = []
    diagnostics: list[str] = []

    def _refresh_and_match(raw_key: bytes, salt_hex: str) -> DatabaseCandidate | None:
        for cand in by_salt.get(salt_hex, []):
            if validate_raw_key(raw_key, cand.page1):
                return cand
        fresh_access = inspect_wechat_db_access(db_root)
        for cand in fresh_access["candidates"]:  # type: ignore[union-attr]
            bucket = by_salt.setdefault(cand.salt.lower(), [])
            if all(existing.path != cand.path for existing in bucket):
                bucket.append(cand)
        for cand in by_salt.get(salt_hex, []):
            if validate_raw_key(raw_key, cand.page1):
                return cand
        return None

    try:
        wait_debugger_fn(proc, startup_delay=lldb_startup_delay)
        launched = launch_fn(resolved_app)
        if isinstance(launched, subprocess.CompletedProcess) and launched.returncode != 0:
            detail = (launched.stderr or launched.stdout or "").strip()
            return {
                "ok": False,
                "status": "wechat_launch_failed",
                "saw_wxready": False,
                "diagnostics": diagnostics,
                "message": f"无法通过系统服务启动微信 ({detail or 'open 返回非零'})；请尝试手动双击打开微信检查系统提示，不要关闭 SIP。",
            }

        deadline = time.monotonic() + max(5.0, float(timeout))
        while time.monotonic() < deadline:
            if proc.stdout is None:
                break

            if pending_keys:
                for raw_key, salt_hex in list(pending_keys):
                    hit = _refresh_and_match(raw_key, salt_hex)
                    if hit is not None:
                        matched_key_hex = raw_key.hex()
                        matched_cand = hit
                        break
                if matched_key_hex:
                    break

            remaining = max(0.1, deadline - time.monotonic())
            wait_sec = min(0.5, remaining)
            use_select = False
            try:
                proc.stdout.fileno()
                use_select = True
            except Exception:
                use_select = False

            if use_select:
                ready, _, _ = select.select([proc.stdout], [], [], wait_sec)
                if not ready:
                    if proc.poll() is not None:
                        break
                    continue

            line = proc.stdout.readline()
            if not line:
                if proc.poll() is not None:
                    break
                continue

            stripped = line.strip()
            if stripped.startswith("WXREADY|"):
                saw_wxready = True
                continue
            if stripped.startswith("WXDETACHED|"):
                if matched_key_hex:
                    break
                continue
            if stripped.startswith("WXSTOP|"):
                target_stopped = True
                if matched_key_hex:
                    break
                if pending_keys:
                    raw_key, salt_hex = pending_keys[-1]
                    hit = _refresh_and_match(raw_key, salt_hex)
                    if hit is not None:
                        matched_key_hex = raw_key.hex()
                        matched_cand = hit
                        break
                try:
                    if proc.stdin and not proc.stdin.closed:
                        proc.stdin.write("process continue\n")
                        proc.stdin.flush()
                        target_stopped = False
                except OSError:
                    pass
                continue

            err = parse_capture_error(stripped)
            if err:
                last_error = err
                break

            parsed = parse_capture_line(stripped)
            if not parsed:
                diag = _sanitize_diag_line(stripped)
                if diag:
                    diagnostics.append(diag)
                    diagnostics = diagnostics[-15:]
                continue

            _count, _rounds, raw_key, salt_hex = parsed
            hit = _refresh_and_match(raw_key, salt_hex)
            if hit is not None:
                matched_key_hex = raw_key.hex()
                matched_cand = hit
                break
            pending_keys.append((raw_key, salt_hex))
    finally:
        _detach_lldb(
            proc,
            stop_file=stop_file,
            target_stopped=target_stopped or bool(matched_key_hex and env["WECHAT_AGENT_EXPECTED_SALTS"]),
        )
        shutil.rmtree(ctl_dir, ignore_errors=True)

    if matched_key_hex and matched_cand is not None:
        return {
            "ok": True,
            "status": "captured",
            "saw_wxready": saw_wxready,
            "key_hex": matched_key_hex,
            "account": matched_cand.account,
            "db_path": str(matched_cand.path),
            "db_source": matched_cand.source,
        }

    diag_tail = " | ".join(diagnostics[-4:]) if diagnostics else ""
    base_msg = last_error or "未在限定时间内捕获到通过 HMAC-SHA512 校验的微信数据库密钥，请确认已在弹出的微信窗口点击「进入微信 / 登录」。"
    if diag_tail:
        base_msg = f"{base_msg} (LLDB 诊断: {diag_tail})"
    return {
        "ok": False,
        "status": "capture_failed",
        "saw_wxready": saw_wxready,
        "diagnostics": diagnostics,
        "message": base_msg,
    }


def capture_raw_key_via_lldb(
    *,
    db_root: Path | None = None,
    app_path: Path = DEFAULT_WECHAT_APP,
    lldb_script: Path = DEFAULT_LLDB_SCRIPT,
    timeout: float = 180.0,
    allow_virgin_login: bool = False,
    allow_sudo_fallback: bool = True,
    lldb_startup_delay: float = 0.0,
    popen_fn: Callable[..., subprocess.Popen] = subprocess.Popen,
    wait_debugger_fn: Callable[..., bool] = _default_wait_for_debugger_ready,
    launch_fn: Callable[[Path], object] = open_wechat_for_console_user,
    quit_fn: Callable[[], bool] = quit_wechat_gracefully,
) -> dict[str, object]:
    """Attach LLDB to WeChat startup, capture CCKeyDerivationPBKDF raw key, verify page-1 HMAC-SHA512."""
    access = inspect_wechat_db_access(db_root)
    if access["status"] == "tcc_denied":
        if sys.platform == "darwin" and popen_fn is _ORIG_SUBPROCESS_POPEN:
            subprocess.run(
                ["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"],
                check=False,
                capture_output=True,
            )
        return {
            "ok": False,
            "status": "tcc_denied",
            "message": (
                "当前终端尚未生效 macOS「完全磁盘访问权限」，无法读取微信本地数据库目录。"
                "请在「系统设置 -> 隐私与安全性 -> 完全磁盘访问权限」勾选当前终端应用，按 Command+Q 彻底退出并重开终端后重试（切勿关闭 SIP）。"
            ),
        }

    candidates: list[DatabaseCandidate] = list(access["candidates"])  # type: ignore[arg-type]
    if not candidates and not allow_virgin_login:
        return {
            "ok": False,
            "status": "no_db_candidates",
            "message": "未找到已加密的微信本地数据库，请先打开微信并扫码登录【工作微信】至少一次后重试。",
        }

    script_path = Path(lldb_script)
    if not script_path.is_file():
        return {"ok": False, "status": "script_missing", "message": f"缺少 LLDB 辅助脚本: {script_path}"}

    by_salt: dict[str, list[DatabaseCandidate]] = {}
    for cand in candidates:
        by_salt.setdefault(cand.salt.lower(), []).append(cand)

    resolved_app = resolve_wechat_app_path(app_path)
    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    is_real_popen = popen_fn is _ORIG_SUBPROCESS_POPEN
    prefer_direct_sudo = (
        is_real_popen and (not is_root) and allow_sudo_fallback and (not _current_process_has_developer_group())
    )

    if prefer_direct_sudo:
        _refresh_sudo_ticket_interactive()
        return _run_single_lldb_capture_attempt(
            use_sudo_lldb=True,
            by_salt=by_salt,
            db_root=db_root,
            resolved_app=resolved_app,
            script_path=script_path,
            timeout=timeout,
            lldb_startup_delay=lldb_startup_delay,
            popen_fn=popen_fn,
            wait_debugger_fn=wait_debugger_fn,
            launch_fn=launch_fn,
            quit_fn=quit_fn,
        )

    first = _run_single_lldb_capture_attempt(
        use_sudo_lldb=False,
        by_salt=by_salt,
        db_root=db_root,
        resolved_app=resolved_app,
        script_path=script_path,
        timeout=timeout,
        lldb_startup_delay=lldb_startup_delay,
        popen_fn=popen_fn,
        wait_debugger_fn=wait_debugger_fn,
        launch_fn=launch_fn,
        quit_fn=quit_fn,
    )
    if first.get("ok") or is_root or not allow_sudo_fallback:
        return first

    diag_joined = " ".join(str(x) for x in (first.get("diagnostics") or [])).lower()
    attach_rejected = (not first.get("saw_wxready")) or any(
        kw in diag_joined for kw in ("attach failed", "not allowed", "operation not permitted", "_developer", "permission")
    )
    if attach_rejected and first.get("status") == "capture_failed":
        print("检测到当前终端会话尚未刷新 _developer 调试组令牌，正在通过 sudo 权限重新挂载 LLDB（请再次在弹出的微信窗口点击「进入微信」）...")
        if is_real_popen:
            _refresh_sudo_ticket_interactive()
        return _run_single_lldb_capture_attempt(
            use_sudo_lldb=True,
            by_salt=by_salt,
            db_root=db_root,
            resolved_app=resolved_app,
            script_path=script_path,
            timeout=timeout,
            lldb_startup_delay=lldb_startup_delay,
            popen_fn=popen_fn,
            wait_debugger_fn=wait_debugger_fn,
            launch_fn=launch_fn,
            quit_fn=quit_fn,
        )
    return first


def _fix_wx_cli_config_ownership_if_sudo() -> None:
    if not (hasattr(os, "geteuid") and os.geteuid() == 0):
        return
    try:
        uid = int(os.environ.get("SUDO_UID", "-1"))
        gid = int(os.environ.get("SUDO_GID", "-1"))
    except ValueError:
        return
    if uid < 0 or gid < 0:
        return
    cfg_root = Path.home() / "Library" / "Application Support" / "wx-cli"
    if not cfg_root.exists():
        return
    for p in [cfg_root, *cfg_root.rglob("*")]:
        try:
            os.chown(p, uid, gid)
        except OSError:
            pass


def configure_wx_cli_key(
    wx_cli_bin: Path,
    *,
    key_hex: str = "",
    wxid: str = "",
    db_root: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> int:
    """Configure or verify saved local database key via `wx-cli key set <account_id> <64-hex-key>`."""
    binary = Path(wx_cli_bin)
    if not binary.is_file():
        raise FileNotFoundError(f"wx-cli binary not found: {binary}")
    clean_key = key_hex.strip().lower()
    if clean_key:
        try:
            raw_bytes = bytes.fromhex(clean_key)
        except ValueError as exc:
            raise ValueError("密钥格式无效：必须为 64 位十六进制字符串（32 字节）") from exc
        if len(raw_bytes) != RAW_KEY_SIZE:
            raise ValueError("密钥长度无效：必须为 64 位十六进制字符串（32 字节）")

        account_id = resolve_wx_cli_account_id(wxid, db_root=db_root)
        if not account_id:
            raise ValueError("wx-cli key set 需要指定微信账号目录 ID（请通过 --wxid 传入，或先登录一次微信）")

        res = runner(
            [str(binary), "key", "set", account_id, clean_key],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            err_msg = (res.stderr or res.stdout or "").replace(clean_key, "<redacted>").strip()
            raise RuntimeError(f"wx-cli key set 失败 (account={account_id}): {err_msg}")
        _fix_wx_cli_config_ownership_if_sudo()
        return 0

    res = runner([str(binary), "doctor"], capture_output=True, text=True, check=False)
    print(res.stdout or res.stderr, end="")
    return res.returncode


def probe_wx_cli_has_account(
    wx_cli_bin: Path,
    *,
    db_root: Path | None = None,
    timeout_seconds: float = 45.0,
    runner: Callable[..., subprocess.CompletedProcess] = _ORIG_SUBPROCESS_RUN,
    active_account_fn: Callable[[Path | None], str] | None = None,
) -> bool:
    """Return True only if wx-cli has a saved raw key covering the active running WeChat (if any) and decrypts >=1 account."""
    binary = Path(wx_cli_bin)
    if not binary.is_file():
        return False
    keyed_accounts: set[str] = set()
    try:
        key_list = runner(
            [str(binary), "key", "list"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if key_list.returncode == 0:
            if "raw=yes" not in (key_list.stdout or ""):
                return False
            keyed_accounts = parse_keyed_wx_cli_accounts(key_list.stdout or "")
    except Exception:
        return False

    eff_active_fn = active_account_fn
    if eff_active_fn is None and runner is _ORIG_SUBPROCESS_RUN:
        eff_active_fn = detect_active_running_wechat_account
    active_acc = (eff_active_fn(db_root) or "").strip() if eff_active_fn is not None else ""
    if active_acc and keyed_accounts:
        if active_acc not in keyed_accounts and not any(
            k == active_acc or k.startswith(f"{active_acc}_") or active_acc.startswith(f"{k}_") for k in keyed_accounts
        ):
            return False

    try:
        src_dir = Path(__file__).resolve().parents[1] / "src"
        if src_dir.is_dir() and str(src_dir) not in sys.path:
            sys.path.insert(0, str(src_dir))
        from wechat_agent.collector_daemon.cli import discover_local_wechat_candidates

        candidates = discover_local_wechat_candidates(
            wx_cli_bin=binary,
            timeout_seconds=timeout_seconds,
        )
        return bool(candidates)
    except Exception:
        return False


def auto_extract_and_configure_key(
    wx_cli_bin: Path,
    *,
    app_path: Path = DEFAULT_WECHAT_APP,
    db_root: Path | None = None,
    lldb_script: Path = DEFAULT_LLDB_SCRIPT,
    wxid: str = "",
    timeout: float = 180.0,
    interactive: bool = True,
) -> int:
    """Full no-SIP Apple Silicon bootstrap: TCC check -> ad-hoc prep -> LLDB capture -> HMAC verify -> wx-cli key set."""
    resolved_app = resolve_wechat_app_path(app_path)

    # 1. Pre-check TCC read access before touching WeChat.app signature.
    access = inspect_wechat_db_access(db_root)
    if access["status"] == "tcc_denied":
        if sys.platform == "darwin":
            subprocess.run(
                ["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"],
                check=False,
                capture_output=True,
            )
        msg = (
            "当前终端尚未生效 macOS「完全磁盘访问权限」，无法读取微信数据库目录。"
            "请在已打开的「系统设置 -> 隐私与安全性 -> 完全磁盘访问权限」勾选当前终端应用，按 Command+Q 彻底退出并重开终端后重试（切勿关闭 SIP）。"
        )
        print(f"⚠️ {msg}", file=sys.stderr)
        print(json.dumps({"ok": False, "status": "tcc_denied", "message": msg}, ensure_ascii=False))
        return 1

    # 2. Prepare WeChat.app for LLDB attachment with SIP enabled (one-time ad-hoc re-sign).
    prep = prepare_wechat_for_lldb(app_path=resolved_app, interactive=interactive)
    if not prep.get("ok"):
        if prep.get("message"):
            print(f"⚠️ {prep['message']}", file=sys.stderr)
        print(json.dumps({k: v for k, v in prep.items() if k != "key_hex"}, ensure_ascii=False))
        return 1

    # 3. Launch LLDB + WeChat once (blocks up to `timeout` seconds until user clicks "进入微信" / logs in).
    print("正在自动重新打开微信以捕获数据库密钥（全程无需关闭 SIP，密钥仅本地校验并写入 wx-cli，不会打印或上传）...")
    print(f"请在弹出的微信窗口点击「进入微信 / 扫码登录工作微信」（脚本将持续等待最多 {int(timeout)} 秒，登录成功后自动继续）...")
    cap = capture_raw_key_via_lldb(
        db_root=db_root,
        app_path=resolved_app,
        lldb_script=lldb_script,
        timeout=timeout,
        allow_virgin_login=True,
        allow_sudo_fallback=True,
        lldb_startup_delay=1.0,
    )
    if not cap.get("ok"):
        if cap.get("message"):
            print(f"⚠️ {cap['message']}", file=sys.stderr)
        print(json.dumps({k: v for k, v in cap.items() if k not in ("key_hex", "diagnostics")}, ensure_ascii=False))
        return 1

    target_account = wxid.strip() or str(cap.get("account") or "").strip()
    configure_wx_cli_key(
        wx_cli_bin,
        key_hex=str(cap["key_hex"]),
        wxid=target_account,
        db_root=db_root,
    )
    if sys.platform == "darwin" and Path(wx_cli_bin).is_file():
        print("密钥校验通过并已写入本地配置，正在预热微信数据库缓存（大聊天记录首次约需 10~30 秒）...")
        subprocess.run(
            [str(wx_cli_bin), "decrypt", "--incremental"],
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
    summary = {
        "ok": True,
        "status": "key_configured",
        "account": target_account,
        "db_source": str(cap.get("db_source") or ""),
    }
    print(json.dumps(summary, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-wechat", action="store_true", help="输出本机 macOS 微信版本兼容性 JSON")
    parser.add_argument("--relax-source", type=Path, default=None, help="放宽本地 wx-cli 源码的 4.2.x 版本号限制")
    parser.add_argument("--wx-cli-bin", type=Path, default=None, help="wx-cli 可执行文件路径")
    parser.add_argument("--set-key", type=str, default="", help="通过 wx-cli key set 写入本地数据库密钥")
    parser.add_argument("--wxid", type=str, default="", help="微信账号目录 ID（例如 wxid_xxx_ab12）")
    parser.add_argument(
        "--probe-ready",
        action="store_true",
        help="探测 wx-cli 是否已保存有效原始密钥且可解密本地微信账号（退出码 0=就绪，1=未就绪）",
    )
    parser.add_argument(
        "--auto-extract-key",
        action="store_true",
        help="免关闭 SIP 自动提取 macOS 微信数据库密钥并写入 wx-cli",
    )
    parser.add_argument("--timeout", type=float, default=180.0, help="LLDB 捕获超时秒数（默认 180）")
    parser.add_argument("--yes", action="store_true", help="跳过重签名交互确认")
    parser.add_argument("--app-path", type=Path, default=DEFAULT_WECHAT_APP, help="WeChat.app 路径")
    parser.add_argument("--db-root", type=Path, default=None, help="xwechat_files 目录路径")
    parser.add_argument("--lldb-script", type=Path, default=DEFAULT_LLDB_SCRIPT, help="wx_lldb_capture.py 路径")
    args = parser.parse_args(argv)

    if args.relax_source is not None:
        cnt = relax_wx_cli_version_whitelist(args.relax_source)
        print(json.dumps({"relaxed_files": cnt}))
        return 0

    if args.probe_ready:
        if args.wx_cli_bin is None:
            parser.error("--probe-ready 需要配合 --wx-cli-bin 使用")
        return 0 if probe_wx_cli_has_account(args.wx_cli_bin) else 1

    if args.auto_extract_key:
        if args.wx_cli_bin is None:
            parser.error("--auto-extract-key 需要配合 --wx-cli-bin 使用")
        return auto_extract_and_configure_key(
            args.wx_cli_bin,
            app_path=args.app_path,
            db_root=args.db_root,
            lldb_script=args.lldb_script,
            wxid=args.wxid,
            timeout=args.timeout,
            interactive=not args.yes,
        )

    if args.wx_cli_bin is not None:
        return configure_wx_cli_key(
            args.wx_cli_bin,
            key_hex=args.set_key,
            wxid=args.wxid,
            db_root=args.db_root,
        )

    info = detect_installed_wechat(args.app_path)
    print(json.dumps(info, ensure_ascii=False))
    return 0 if info.get("supported") else 1


if __name__ == "__main__":
    raise SystemExit(main())
