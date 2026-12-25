from __future__ import annotations

from contextlib import closing
import errno
import hashlib
import hmac
import importlib.util
import io
from pathlib import Path
import re
import struct
import subprocess
import tarfile
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
import pytest

from wechat_agent.api.app import Services, create_app
from wechat_agent.cloud.auth import CLOUD_SHARED_ACCOUNT_ID, hash_password
from wechat_agent.config import Settings
from wechat_agent.storage.db import migrate, open_db

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_wx_key_module():
    path = REPO_ROOT / "scripts/wx_key_macos_42.py"
    spec = importlib.util.spec_from_file_location("wx_key_macos_42_audit", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_encrypted_page1(raw_key: bytes, salt: bytes) -> bytes:
    assert len(raw_key) == 32 and len(salt) == 16
    body = b"\xAB" * (4096 - 16 - 64)
    enc_key = hashlib.pbkdf2_hmac("sha512", raw_key, salt, 256000, dklen=32)
    mac_salt = bytes(b ^ 0x3A for b in salt)
    mac_key = hashlib.pbkdf2_hmac("sha512", enc_key, mac_salt, 2, dklen=32)
    mac = hmac.new(mac_key, body + struct.pack("<I", 1), hashlib.sha512).digest()
    return salt + body + mac


def _wal_checksum(data: bytes, s1: int, s2: int, big_endian: bool) -> tuple[int, int]:
    fmt = ">II" if big_endian else "<II"
    for offset in range(0, len(data), 8):
        w0, w1 = struct.unpack_from(fmt, data, offset)
        s1 = (s1 + w0 + s2) & 0xFFFFFFFF
        s2 = (s2 + w1 + s1) & 0xFFFFFFFF
    return s1, s2


def _make_wal_with_page1(page1: bytes) -> bytes:
    magic = 0x377F0683
    salt1, salt2 = 111, 222
    hdr_prefix = struct.pack(">IIIIII", magic, 3007000, 4096, 0, salt1, salt2)
    s1, s2 = _wal_checksum(hdr_prefix, 0, 0, True)
    hdr = hdr_prefix + struct.pack(">II", s1, s2)

    frame_prefix = struct.pack(">IIII", 1, 1, salt1, salt2)
    fs1, fs2 = _wal_checksum(frame_prefix[:8], s1, s2, True)
    fs1, fs2 = _wal_checksum(page1, fs1, fs2, True)
    frame_hdr = frame_prefix + struct.pack(">II", fs1, fs2)
    return hdr + frame_hdr + page1


def test_validate_raw_key_and_parse_lines():
    mod = _load_wx_key_module()
    raw_key = bytes.fromhex("11" * 32)
    salt = bytes.fromhex("22" * 16)
    page1 = _make_encrypted_page1(raw_key, salt)

    assert mod.validate_raw_key(raw_key, page1) is True
    assert mod.validate_raw_key(bytes.fromhex("33" * 32), page1) is False

    parsed = mod.parse_capture_line(f"WXKEY|1|256000|{raw_key.hex()}|{salt.hex()}\n")
    assert parsed == (1, 256000, raw_key, salt.hex())
    assert mod.parse_capture_line("WXREADY|1|2") is None
    assert mod.parse_capture_error("WXERR|BREAKPOINT_NOT_FOUND|CCKeyDerivationPBKDF") == (
        "WXERR|BREAKPOINT_NOT_FOUND|CCKeyDerivationPBKDF"
    )


def test_discover_db_candidates_wal_fallback_and_tcc_eperm_distinction(tmp_path: Path, monkeypatch):
    mod = _load_wx_key_module()
    db_storage = tmp_path / "wxid_work_ab12" / "db_storage"
    (db_storage / "session").mkdir(parents=True)
    (db_storage / "contact").mkdir(parents=True)
    (tmp_path / "all_users" / "db_storage").mkdir(parents=True)

    raw_key = bytes.fromhex("44" * 32)
    salt_main = bytes.fromhex("55" * 16)
    (db_storage / "session" / "session.db").write_bytes(_make_encrypted_page1(raw_key, salt_main))
    (db_storage / "plain.db").write_bytes(b"SQLite format 3\x00" + b"\x00" * (4096 - 16))
    (tmp_path / "all_users" / "db_storage" / "session.db").write_bytes(_make_encrypted_page1(raw_key, salt_main))

    salt_wal = bytes.fromhex("66" * 16)
    wal_db = db_storage / "contact" / "contact.db"
    wal_db.write_bytes(b"\x00" * 4096)
    Path(f"{wal_db}-wal").write_bytes(_make_wal_with_page1(_make_encrypted_page1(raw_key, salt_wal)))

    cands = mod.discover_wechat_db_candidates(tmp_path)
    assert len(cands) == 2
    assert {c.account for c in cands} == {"wxid_work_ab12"}
    assert cands[0].relative_path == "session/session.db"
    assert cands[0].source == "main"
    assert cands[1].relative_path == "contact/contact.db"
    assert cands[1].source == "wal"

    # TCC EPERM must NEVER be collapsed into no_db_candidates
    blocked_root = tmp_path / "tcc_blocked"
    blocked_root.mkdir()
    orig_iterdir = Path.iterdir

    def _eperm_iterdir(self):
        if self == blocked_root:
            raise PermissionError(errno.EPERM, "Operation not permitted", str(self))
        return orig_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", _eperm_iterdir)
    access = mod.inspect_wechat_db_access(blocked_root)
    assert access["status"] == "tcc_denied"
    assert len(access["access_errors"]) == 1


def test_check_signature_and_prepare_wechat_for_lldb_guards(tmp_path: Path):
    mod = _load_wx_key_module()
    # Place app inside a directory named 'runtime' to ensure path doesn't false-positive Hardened Runtime
    app = tmp_path / "runtime" / "WeChat.app"
    contents = app / "Contents"
    contents.mkdir(parents=True)
    (contents / "Info.plist").write_bytes(
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">'
        b'<plist version="1.0"><dict><key>CFBundleShortVersionString</key><string>4.2.1.12</string></dict></plist>'
    )

    # 1. Mac App Store receipt rejected
    mas_dir = contents / "_MASReceipt"
    mas_dir.mkdir()
    (mas_dir / "receipt").write_bytes(b"mas")
    res_mas = mod.prepare_wechat_for_lldb(app, interactive=False)
    assert res_mas["ok"] is False and res_mas["status"] == "app_store_unsupported"
    (mas_dir / "receipt").unlink()

    # 2. Already ad-hoc inside /runtime/ path -> ready_for_lldb True, idempotent
    def runner_adhoc(cmd, **_kwargs):
        if cmd[:2] == ["xcrun", "--find"]:
            return subprocess.CompletedProcess(cmd, 0, "/usr/bin/lldb\n", "")
        if cmd[:2] == ["codesign", "-dv"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                "",
                f"Executable={app}/Contents/MacOS/WeChat\nSignature=adhoc\nCodeDirectory v=20400 size=100 flags=0x2(adhoc)\n",
            )
        if cmd[:2] == ["codesign", "--verify"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:3] == ["codesign", "-d", "--entitlements"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                '<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><dict><key>com.apple.security.get-task-allow</key><true/></dict></plist>',
                "",
            )
        raise AssertionError(f"Unexpected command: {cmd}")

    res_ready = mod.prepare_wechat_for_lldb(app, runner=runner_adhoc, interactive=False)
    assert res_ready["ok"] is True and res_ready["status"] == "already_ready"

    # 3. Fails closed if WeChat refuses to quit (never runs codesign on running WeChat)
    monkeypatch_time = [0.0]

    def runner_stuck_wechat(cmd, **_kwargs):
        if cmd[:2] == ["xcrun", "--find"]:
            return subprocess.CompletedProcess(cmd, 0, "/usr/bin/lldb\n", "")
        if cmd[:2] == ["codesign", "-dv"]:
            return subprocess.CompletedProcess(
                cmd, 0, "", "Signature size=9000\nCodeDirectory v=20500 size=100 flags=0x10000(runtime)\n"
            )
        if cmd[:2] == ["pgrep", "-x"]:
            monkeypatch_time[0] += 10.0
            return subprocess.CompletedProcess(cmd, 0, "12345\n", "")
        if cmd[0] == "osascript":
            return subprocess.CompletedProcess(cmd, 1, "", "User canceled (-128)")
        if "codesign" in cmd and "--sign" in cmd:
            raise AssertionError("Must NEVER run codesign while WeChat is still running")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    orig_monotonic = mod.time.monotonic
    orig_sleep = mod.time.sleep
    mod.time.monotonic = lambda: monkeypatch_time[0]
    mod.time.sleep = lambda _s: None
    try:
        res_stuck = mod.prepare_wechat_for_lldb(app, runner=runner_stuck_wechat, interactive=False)
        assert res_stuck["ok"] is False and res_stuck["status"] == "wechat_still_running"
    finally:
        mod.time.monotonic = orig_monotonic
        mod.time.sleep = orig_sleep

    # 4. Hardened Runtime -> graceful quit -> DevToolsSecurity -> codesign --sign - -> verify
    calls: list[list[str]] = []
    dv_count = 0

    def runner_resign(cmd, **_kwargs):
        nonlocal dv_count
        calls.append(list(cmd))
        if cmd[:2] == ["xcrun", "--find"]:
            return subprocess.CompletedProcess(cmd, 0, "/usr/bin/lldb\n", "")
        if cmd[:2] == ["codesign", "-dv"]:
            dv_count += 1
            if dv_count == 1:
                return subprocess.CompletedProcess(
                    cmd, 0, "", "Signature size=9000\nCodeDirectory v=20500 size=100 flags=0x10000(runtime)\n"
                )
            return subprocess.CompletedProcess(
                cmd, 0, "", "Signature=adhoc\nCodeDirectory v=20400 size=100 flags=0x2(adhoc)\n"
            )
        if cmd[:2] == ["pgrep", "-x"]:
            return subprocess.CompletedProcess(cmd, 1, "", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    res_prep = mod.prepare_wechat_for_lldb(app, runner=runner_resign, interactive=False)
    assert res_prep["ok"] is True and res_prep["status"] == "prepared"
    assert any("DevToolsSecurity" in c for c in calls)
    assert any("codesign" in c and "--entitlements" in c and "--deep" not in c for c in calls)


def test_capture_raw_key_via_lldb_existing_and_virgin_first_login(tmp_path: Path):
    mod = _load_wx_key_module()
    fake_script = tmp_path / "wx_lldb_capture.py"
    fake_script.write_text("# stub\n", encoding="utf-8")

    # Case A: Existing DB on disk, first WXSTOP has wrong key (must auto-continue!), second matches
    existing_root = tmp_path / "existing"
    sess_dir = existing_root / "wxid_demo_9a8b" / "db_storage" / "session"
    sess_dir.mkdir(parents=True)
    good_key = bytes.fromhex("77" * 32)
    bad_key = bytes.fromhex("12" * 32)
    salt = bytes.fromhex("88" * 16)
    (sess_dir / "session.db").write_bytes(_make_encrypted_page1(good_key, salt))

    stdin_a = io.StringIO()
    stdout_a = io.StringIO(
        f"WXREADY|1|1\n"
        f"WXKEY|1|256000|{bad_key.hex()}|{salt.hex()}\n"
        f"WXSTOP|1\n"
        f"WXKEY|2|256000|{good_key.hex()}|{salt.hex()}\n"
        f"WXSTOP|2\n"
    )
    proc_a = MagicMock()
    proc_a.stdin = stdin_a
    proc_a.stdout = stdout_a
    proc_a.poll.return_value = None
    proc_a.wait.return_value = 0

    res_a = mod.capture_raw_key_via_lldb(
        db_root=existing_root,
        app_path=tmp_path / "WeChat.app",
        lldb_script=fake_script,
        timeout=10.0,
        popen_fn=lambda *a, **kw: proc_a,
        launch_fn=lambda _p: subprocess.CompletedProcess(["open"], 0, "", ""),
        quit_fn=lambda: True,
    )
    assert res_a["ok"] is True
    assert res_a["key_hex"] == good_key.hex()
    assert res_a["account"] == "wxid_demo_9a8b"
    assert "process continue\n" in stdin_a.getvalue()
    assert "process detach\nquit\n" in stdin_a.getvalue()

    # Case B: Brand-new virgin Mac (0 DBs before WeChat launches; DB written during launch_fn!)
    virgin_root = tmp_path / "virgin"
    virgin_root.mkdir()
    virgin_key = bytes.fromhex("99" * 32)
    virgin_salt = bytes.fromhex("aa" * 16)

    stdin_b = io.StringIO()
    stdout_b = io.StringIO(
        f"WXREADY|1|1\nWXKEY|1|256000|{virgin_key.hex()}|{virgin_salt.hex()}\n"
    )
    proc_b = MagicMock()
    proc_b.stdin = stdin_b
    proc_b.stdout = stdout_b
    proc_b.poll.return_value = None
    proc_b.wait.return_value = 0

    def _virgin_launch(_app: Path):
        new_db_dir = virgin_root / "wxid_brandnew_1f2e" / "db_storage" / "session"
        new_db_dir.mkdir(parents=True)
        (new_db_dir / "session.db").write_bytes(_make_encrypted_page1(virgin_key, virgin_salt))
        return subprocess.CompletedProcess(["open"], 0, "", "")

    res_b = mod.capture_raw_key_via_lldb(
        db_root=virgin_root,
        app_path=tmp_path / "WeChat.app",
        lldb_script=fake_script,
        timeout=10.0,
        allow_virgin_login=True,
        popen_fn=lambda *a, **kw: proc_b,
        launch_fn=_virgin_launch,
        quit_fn=lambda: True,
    )
    assert res_b["ok"] is True
    assert res_b["key_hex"] == virgin_key.hex()
    assert res_b["account"] == "wxid_brandnew_1f2e"
    assert "process interrupt\nprocess detach\nquit\n" in stdin_b.getvalue()


def test_configure_wx_cli_key_positional_syntax_and_secret_redaction(tmp_path: Path):
    mod = _load_wx_key_module()
    fake_bin = tmp_path / "wx-cli"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    db_root = tmp_path / "xwechat_files"
    (db_root / "wxid_sales01_c3d4" / "db_storage").mkdir(parents=True)

    calls: list[list[str]] = []
    secret_hex = "ab" * 32

    def ok_runner(cmd, **_kwargs):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "Key saved\n", "")

    # Passing short wxid resolves to exact xwechat_files directory name `wxid_sales01_c3d4`
    rc = mod.configure_wx_cli_key(
        fake_bin,
        key_hex=secret_hex,
        wxid="wxid_sales01",
        db_root=db_root,
        runner=ok_runner,
    )
    assert rc == 0
    assert calls == [[str(fake_bin), "key", "set", "wxid_sales01_c3d4", secret_hex]]

    # Failure redacts secret key material from exception text
    def fail_runner(cmd, **_kwargs):
        return subprocess.CompletedProcess(cmd, 1, "", f"failed for {secret_hex}")

    with pytest.raises(RuntimeError) as exc_info:
        mod.configure_wx_cli_key(
            fake_bin,
            key_hex=secret_hex,
            wxid="wxid_sales01_c3d4",
            db_root=db_root,
            runner=fail_runner,
        )
    assert secret_hex not in str(exc_info.value)
    assert "<redacted>" in str(exc_info.value)


def test_probe_wx_cli_has_account_checks_key_list_and_candidates(tmp_path: Path, monkeypatch):
    mod = _load_wx_key_module()
    fake_bin = tmp_path / "wx-cli"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    # 1. No raw=yes in `wx-cli key list` -> fast False without spawning worker
    assert (
        mod.probe_wx_cli_has_account(
            fake_bin,
            runner=lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, "No keys stored.\n", ""),
        )
        is False
    )

    # 2. `raw=yes` present -> delegates to real `discover_local_wechat_candidates`
    import wechat_agent.collector_daemon.cli as daemon_cli

    monkeypatch.setattr(
        daemon_cli,
        "discover_local_wechat_candidates",
        lambda **_kw: [{"wxid": "wxid_sales01", "nickname": "销售一号"}],
    )
    assert (
        mod.probe_wx_cli_has_account(
            fake_bin,
            runner=lambda cmd, **_kw: subprocess.CompletedProcess(
                cmd, 0, "wxid_sales01_c3d4 (v4.2.1, raw=yes enc=0 img=no)\n", ""
            ),
        )
        is True
    )


def test_bundle_tarball_and_bash32_scripts_zero_dev_assumptions(tmp_path: Path):
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute(
            "INSERT INTO accounts(account_id, display_name) VALUES (?, 'Cloud Shared')",
            (CLOUD_SHARED_ACCOUNT_ID,),
        )
        conn.execute(
            """
            INSERT INTO cloud_users(user_id, username, display_name, password_hash, role, allowed_regions_json, active)
            VALUES ('u_admin', 'admin', '管理员', ?, 'admin', '["eu"]', 1)
            """,
            (hash_password("pass_123"),),
        )
        conn.commit()

    settings = Settings(
        data_dir=tmp_path,
        run_mode="cloud",
        admin_init_username="admin",
        admin_init_password="admin_password_123",
        session_secret="cloud-lldb-bundle-test-secret-32c",
    )
    app = create_app(settings, Services(auto_run=False))
    with TestClient(app) as client:
        r_login = client.post("/api/cloud/auth/login", json={"username": "admin", "password": "pass_123"})
        assert r_login.status_code == 200
        tok = client.get("/api/cloud/me/collector-onboarding").json()["bind_token"]
        install_sh = client.get(f"/api/collector/v1/install.sh?token={tok}").text
        bundle_bytes = client.get(f"/api/collector/v1/bundle.tar.gz?token={tok}").content

    with tarfile.open(fileobj=io.BytesIO(bundle_bytes), mode="r:gz") as tf:
        names = set(tf.getnames())
    assert "scripts/wx_key_macos_42.py" in names
    assert "scripts/wx_lldb_capture.py" in names

    unbraced_utf8_re = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*[^\x00-\x7F]")
    for label, content in (
        ("install.sh", install_sh),
        ("scripts/install-mac-collector.sh", (REPO_ROOT / "scripts/install-mac-collector.sh").read_text(encoding="utf-8")),
    ):
        assert "--probe-ready" in content, label
        assert "--auto-extract-key" in content, label
        assert "(: </dev/tty) 2>/dev/null" in content, label
        assert "[[ -r /dev/tty ]]" not in content, label
        assert unbraced_utf8_re.findall(content) == [], label
        syn = subprocess.run(["bash", "-n"], input=content, text=True, capture_output=True, check=False)
        assert syn.returncode == 0, f"{label}: {syn.stderr}"


def test_lldb_capture_script_allows_pending_zero_locations_at_dyld_start_and_sync_detaches(tmp_path: Path, monkeypatch):
    import sys
    import types

    raw_key = bytes.fromhex("55" * 32)
    salt = bytes.fromhex("66" * 16)
    page1 = _make_encrypted_page1(raw_key, salt)
    cand_file = tmp_path / "candidates.json"
    import json

    cand_file.write_text(
        json.dumps([{"account": "wxid_dmj_1a2b", "salt": salt.hex(), "page1_hex": page1.hex()}]),
        encoding="utf-8",
    )

    monkeypatch.setenv("WECHAT_AGENT_CANDIDATES_FILE", str(cand_file))
    monkeypatch.setenv("WECHAT_AGENT_CAPTURE_TIMEOUT", "30")

    fake_lldb = types.ModuleType("lldb")
    fake_lldb.eStateStopped = 5
    fake_lldb.eStateExited = 10
    fake_lldb.eStateCrashed = 8
    fake_lldb.eStateDetached = 9

    class FakeSBError:
        def Success(self):
            return True

    fake_lldb.SBError = FakeSBError
    monkeypatch.setitem(sys.modules, "lldb", fake_lldb)

    cap_path = REPO_ROOT / "scripts/wx_lldb_capture.py"
    spec = importlib.util.spec_from_file_location("wx_lldb_capture_test", cap_path)
    assert spec and spec.loader
    cap_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cap_mod)

    events: list[str] = []

    class FakeBP:
        def IsValid(self):
            return True

        def GetNumLocations(self):
            # Simulates _dyld_start before libSystem.B.dylib / CommonCrypto is mapped!
            return 0

        def GetID(self):
            return 1

        def SetScriptCallbackFunction(self, fn_name):
            events.append(f"cb:{fn_name}")

    class FakeReg:
        def __init__(self, val: int):
            self._v = val

        def GetValueAsUnsigned(self):
            return self._v

    class FakeProcess:
        def __init__(self):
            self._state = fake_lldb.eStateStopped
            self.detached = False

        def IsValid(self):
            return True

        def GetState(self):
            return self._state

        def ReadMemory(self, ptr, length, _err):
            return raw_key if ptr == 0x1000 else salt

        def Continue(self):
            events.append("continue")
            # Simulate user clicking "进入微信" 5 seconds later, triggering pbkdf_callback
            frame = FakeFrame(self)
            stopped = cap_mod.pbkdf_callback(frame, None, None)
            assert stopped is True
            self._state = fake_lldb.eStateStopped
            return FakeSBError()

        def Detach(self):
            self.detached = True
            self._state = fake_lldb.eStateDetached
            events.append("detach")

    class FakeThread:
        def __init__(self, proc):
            self._p = proc

        def GetProcess(self):
            return self._p

    class FakeFrame:
        def __init__(self, proc):
            self._t = FakeThread(proc)
            self._regs = {"x1": 0x1000, "x2": 32, "x3": 0x2000, "x4": 16, "x6": 256000}

        def GetThread(self):
            return self._t

        def FindRegister(self, name):
            return FakeReg(self._regs[name])

    proc = FakeProcess()

    class FakeTarget:
        def BreakpointCreateByName(self, name):
            assert name == "CCKeyDerivationPBKDF"
            return FakeBP()

        def GetProcess(self):
            return proc

    class FakeDebugger:
        def SetAsync(self, val):
            events.append(f"async:{val}")

        def GetSelectedTarget(self):
            return FakeTarget()

    out_buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_buf)
    cap_mod.setup(FakeDebugger(), "", None, {})
    printed = out_buf.getvalue()

    assert "WXERR|BREAKPOINT_NOT_FOUND" not in printed
    assert "WXREADY|1|0" in printed
    assert f"WXKEY|1|256000|{raw_key.hex()}|{salt.hex()}" in printed
    assert "WXDETACHED|1" in printed
    assert proc.detached is True
    assert "async:False" in events


def test_capture_retries_with_sudo_lldb_when_first_session_attach_rejected(tmp_path: Path, monkeypatch):
    mod = _load_wx_key_module()
    monkeypatch.setattr(mod.os, "geteuid", lambda: 501)

    db_dir = tmp_path / "wxid_dmj_1a2b" / "db_storage" / "session"
    db_dir.mkdir(parents=True)
    raw_key = bytes.fromhex("ab" * 32)
    salt = bytes.fromhex("cd" * 16)
    (db_dir / "session.db").write_bytes(_make_encrypted_page1(raw_key, salt))
    fake_script = tmp_path / "wx_lldb_capture.py"
    fake_script.write_text("# stub\n", encoding="utf-8")

    spawned_cmds: list[list[str]] = []

    def fake_popen(cmd, **_kwargs):
        spawned_cmds.append(list(cmd))
        p = MagicMock()
        p.stdin = io.StringIO()
        if len(spawned_cmds) == 1:
            # First non-sudo attempt fails immediately because _developer group isn't active in current login session
            p.stdout = io.StringIO("error: attach failed: Not allowed to attach to process\n")
            p.poll.return_value = 1
            p.returncode = 1
        else:
            # Second attempt uses sudo /usr/bin/lldb and succeeds
            p.stdout = io.StringIO(
                f"WXREADY|1|0\nWXKEY|1|256000|{raw_key.hex()}|{salt.hex()}\nWXDETACHED|1\n"
            )
            p.poll.return_value = 0
            p.returncode = 0
        p.wait.return_value = 0
        return p

    res = mod.capture_raw_key_via_lldb(
        db_root=tmp_path,
        app_path=tmp_path / "WeChat.app",
        lldb_script=fake_script,
        timeout=10.0,
        popen_fn=fake_popen,
        launch_fn=lambda _p: subprocess.CompletedProcess(["open"], 0, "", ""),
        quit_fn=lambda: True,
    )
    assert res["ok"] is True
    assert res["key_hex"] == raw_key.hex()
    assert len(spawned_cmds) == 2
    assert spawned_cmds[0][0] == "/usr/bin/lldb"
    assert spawned_cmds[1][:2] == ["sudo", "/usr/bin/lldb"]


def test_prepare_clears_xattr_and_handles_app_management_tcc_cleanly(tmp_path: Path):
    mod = _load_wx_key_module()
    app = tmp_path / "WeChat.app"
    contents = app / "Contents"
    contents.mkdir(parents=True)
    (contents / "Info.plist").write_bytes(
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">'
        b'<plist version="1.0"><dict><key>CFBundleShortVersionString</key><string>4.2.1</string></dict></plist>'
    )

    seen_xattr = False

    def runner_app_mgmt_denied(cmd, **_kwargs):
        nonlocal seen_xattr
        if cmd[:2] == ["xcrun", "--find"]:
            return subprocess.CompletedProcess(cmd, 0, "/usr/bin/lldb\n", "")
        if cmd[:2] == ["codesign", "-dv"]:
            return subprocess.CompletedProcess(
                cmd, 0, "", "Signature size=9000\nCodeDirectory v=20500 size=100 flags=0x10000(runtime)\n"
            )
        if cmd[:2] == ["pgrep", "-x"]:
            return subprocess.CompletedProcess(cmd, 1, "", "")
        if "xattr" in cmd and "-cr" in cmd:
            seen_xattr = True
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if "codesign" in cmd and "--sign" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", f"{app}: replacing existing signature\nOperation not permitted\n")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    res = mod.prepare_wechat_for_lldb(app, runner=runner_app_mgmt_denied, interactive=False)
    assert seen_xattr is True
    assert res["ok"] is False
    assert res["status"] == "app_management_denied"
    assert "App 管理" in str(res["message"])


def test_lldb_capture_watchdog_interrupts_blocking_continue_on_stop_file(tmp_path: Path, monkeypatch):
    import sys
    import threading
    import time
    import types

    stop_file = tmp_path / "stop.flag"
    monkeypatch.setenv("WECHAT_AGENT_CANDIDATES_FILE", "")
    monkeypatch.setenv("WECHAT_AGENT_STOP_FILE", str(stop_file))
    monkeypatch.setenv("WECHAT_AGENT_CAPTURE_TIMEOUT", "30")

    fake_lldb = types.ModuleType("lldb")
    fake_lldb.eStateStopped = 5
    fake_lldb.eStateExited = 10
    fake_lldb.eStateCrashed = 8
    fake_lldb.eStateDetached = 9

    class FakeSBError:
        def Success(self):
            return True

    fake_lldb.SBError = FakeSBError
    monkeypatch.setitem(sys.modules, "lldb", fake_lldb)

    cap_path = REPO_ROOT / "scripts/wx_lldb_capture.py"
    spec = importlib.util.spec_from_file_location("wx_lldb_capture_watchdog_test", cap_path)
    assert spec and spec.loader
    cap_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cap_mod)

    interrupted = threading.Event()

    class FakeBP:
        def IsValid(self):
            return True

        def GetNumLocations(self):
            return 0

        def GetID(self):
            return 1

        def SetScriptCallbackFunction(self, _fn_name):
            pass

    class FakeProcess:
        def __init__(self):
            self._state = fake_lldb.eStateStopped
            self.detached = False

        def IsValid(self):
            return True

        def GetState(self):
            return self._state

        def Continue(self):
            # Block until SendAsyncInterrupt() is called by watchdog after stop_file appears
            ok = interrupted.wait(timeout=3.0)
            assert ok is True
            self._state = fake_lldb.eStateStopped
            return FakeSBError()

        def SendAsyncInterrupt(self):
            interrupted.set()

        def Detach(self):
            self.detached = True
            self._state = fake_lldb.eStateDetached

    proc = FakeProcess()

    class FakeTarget:
        def BreakpointCreateByName(self, _name):
            return FakeBP()

        def GetProcess(self):
            return proc

    class FakeDebugger:
        def SetAsync(self, _val):
            pass

        def GetSelectedTarget(self):
            return FakeTarget()

    def _delayed_stop_writer():
        time.sleep(0.35)
        stop_file.write_text("1\n", encoding="utf-8")

    writer = threading.Thread(target=_delayed_stop_writer, daemon=True)
    writer.start()

    out_buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_buf)
    t0 = time.monotonic()
    cap_mod.setup(FakeDebugger(), "", None, {})
    elapsed = time.monotonic() - t0

    assert elapsed < 2.5
    assert proc.detached is True
    assert "WXDETACHED|1" in out_buf.getvalue()


def test_non_deep_bundle_resign_filters_team_plist_keys_and_refreshes_inode(tmp_path: Path):
    import plistlib

    mod = _load_wx_key_module()
    app = tmp_path / "WeChat.app"
    macos_dir = app / "Contents" / "MacOS"
    macos_dir.mkdir(parents=True)
    exe = macos_dir / "WeChat"
    exe.write_bytes(b"\xcf\xfa\xed\xfe" + b"0" * 64)
    exe.chmod(0o755)
    old_inode = exe.stat().st_ino
    prov = app / "Contents" / "embedded.provisionprofile"
    prov.write_bytes(b"team-profile")
    (app / "Contents" / "Info.plist").write_bytes(
        plistlib.dumps({"CFBundleShortVersionString": "4.2.1.12", "CFBundleExecutable": "WeChat"})
    )

    raw_ent = plistlib.dumps(
        {
            "com.apple.security.app-sandbox": True,
            "com.apple.security.network.client": True,
            "com.apple.security.device.camera": True,
            "com.apple.developer.team-identifier": "5A4RE8SF68",
            "com.apple.application-identifier": "5A4RE8SF68.com.tencent.xinWeChat",
            "keychain-access-groups": ["5A4RE8SF68.com.tencent.xinWeChat"],
            "com.apple.developer.associated-domains": ["applinks:weixin.qq.com"],
            "aps-environment": "production",
        }
    )

    filtered = mod.build_local_bundle_entitlements(raw_ent)
    assert filtered["com.apple.security.app-sandbox"] is True
    assert filtered["com.apple.security.network.client"] is True
    assert filtered["com.apple.security.get-task-allow"] is True
    assert filtered["com.apple.security.cs.disable-library-validation"] is True
    assert "com.apple.developer.team-identifier" not in filtered
    assert "com.apple.application-identifier" not in filtered
    assert "keychain-access-groups" not in filtered
    assert "aps-environment" not in filtered

    sign_cmds: list[list[str]] = []
    dv_n = 0

    def fake_runner(cmd, **_kw):
        nonlocal dv_n
        if cmd[:2] == ["xcrun", "--find"]:
            return subprocess.CompletedProcess(cmd, 0, "/usr/bin/lldb\n", "")
        if cmd[:2] == ["codesign", "-dv"]:
            dv_n += 1
            if dv_n == 1:
                return subprocess.CompletedProcess(cmd, 0, "", "CodeDirectory v=20500 size=100 flags=0x10000(runtime)\n")
            return subprocess.CompletedProcess(cmd, 0, "", "Signature=adhoc\nCodeDirectory v=20400 size=100 flags=0x2(adhoc)\n")
        if cmd[:3] == ["codesign", "-d", "--entitlements"]:
            return subprocess.CompletedProcess(cmd, 0, raw_ent.decode("utf-8"), "")
        if cmd[:2] == ["pgrep", "-x"] or cmd[:2] == ["pgrep", "-f"]:
            return subprocess.CompletedProcess(cmd, 1, "", "")
        if "codesign" in cmd and "--sign" in cmd:
            sign_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    res = mod.prepare_wechat_for_lldb(app, runner=fake_runner, interactive=False)
    assert res["ok"] is True
    assert len(sign_cmds) == 1
    assert "--deep" not in sign_cmds[0]
    assert "--preserve-metadata=identifier,entitlements" not in sign_cmds[0]
    assert "--entitlements" in sign_cmds[0]
    assert not prov.exists()
    assert (app / "Contents" / ".embedded.provisionprofile.bak").is_file()
    assert exe.stat().st_ino != old_inode


def test_probe_ready_detects_unkeyed_active_running_account_on_multi_account_mac(tmp_path: Path, monkeypatch):
    mod = _load_wx_key_module()
    fake_bin = tmp_path / "wx-cli"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    import wechat_agent.collector_daemon.cli as daemon_cli

    monkeypatch.setattr(
        daemon_cli,
        "discover_local_wechat_candidates",
        lambda **_kw: [{"wxid": "wxid_personal", "nickname": "私人号"}],
    )

    # Personal account has raw=yes, but currently active running WeChat is wxid_work_9999 (unkeyed!)
    ready = mod.probe_wx_cli_has_account(
        fake_bin,
        runner=lambda cmd, **_kw: subprocess.CompletedProcess(
            cmd, 0, "wxid_personal_1111 (v4.2.1, raw=yes enc=0 img=no)\n", ""
        ),
        active_account_fn=lambda _root=None: "wxid_work_9999",
    )
    assert ready is False

    # Once active running account wxid_work_9999 also has raw=yes -> ready is True
    ready2 = mod.probe_wx_cli_has_account(
        fake_bin,
        runner=lambda cmd, **_kw: subprocess.CompletedProcess(
            cmd,
            0,
            "wxid_personal_1111 (v4.2.1, raw=yes enc=0 img=no)\nwxid_work_9999 (v4.2.1, raw=yes enc=0 img=no)\n",
            "",
        ),
        active_account_fn=lambda _root=None: "wxid_work_9999",
    )
    assert ready2 is True


def test_capture_waits_for_debugger_ready_before_launching_wechat_and_x86_64_abi(tmp_path: Path, monkeypatch):
    import sys
    import types

    mod = _load_wx_key_module()
    db_dir = tmp_path / "wxid_x86_1a2b" / "db_storage" / "session"
    db_dir.mkdir(parents=True)
    raw_key = bytes.fromhex("34" * 32)
    salt = bytes.fromhex("56" * 16)
    page1 = _make_encrypted_page1(raw_key, salt)
    (db_dir / "session.db").write_bytes(page1)
    fake_script = tmp_path / "wx_lldb_capture.py"
    fake_script.write_text("# stub\n", encoding="utf-8")

    order: list[str] = []

    def fake_popen(_cmd, **_kw):
        order.append("popen")
        p = MagicMock()
        p.stdin = io.StringIO()
        p.stdout = io.StringIO(f"WXREADY|1|0\nWXKEY|1|256000|{raw_key.hex()}|{salt.hex()}\nWXDETACHED|1\n")
        p.poll.return_value = 0
        p.returncode = 0
        p.wait.return_value = 0
        return p

    def fake_wait_debugger(_proc, **_kw):
        order.append("wait_debugger")
        return True

    def fake_launch(_app):
        order.append("launch_wechat")
        return subprocess.CompletedProcess(["open"], 0, "", "")

    res = mod.capture_raw_key_via_lldb(
        db_root=tmp_path,
        app_path=tmp_path / "WeChat.app",
        lldb_script=fake_script,
        timeout=10.0,
        popen_fn=fake_popen,
        wait_debugger_fn=fake_wait_debugger,
        launch_fn=fake_launch,
        quit_fn=lambda: True,
    )
    assert res["ok"] is True
    assert order == ["popen", "wait_debugger", "launch_wechat"]

    # Also verify x86_64 SysV ABI support in wx_lldb_capture.py
    cand_file = tmp_path / "cands_x86.json"
    import json

    cand_file.write_text(json.dumps([{"account": "wxid_x86_1a2b", "salt": salt.hex(), "page1_hex": page1.hex()}]))
    monkeypatch.setenv("WECHAT_AGENT_CANDIDATES_FILE", str(cand_file))

    fake_lldb = types.ModuleType("lldb")
    fake_lldb.eStateStopped = 5
    fake_lldb.eStateExited = 10
    fake_lldb.eStateCrashed = 8
    fake_lldb.eStateDetached = 9

    class FakeSBError:
        def Success(self):
            return True

    fake_lldb.SBError = FakeSBError
    monkeypatch.setitem(sys.modules, "lldb", fake_lldb)

    spec = importlib.util.spec_from_file_location("wx_lldb_x86_test", REPO_ROOT / "scripts/wx_lldb_capture.py")
    cap_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cap_mod)

    class FakeReg:
        def __init__(self, v):
            self._v = v

        def GetValueAsUnsigned(self):
            return self._v

    class FakeProcX86:
        def __init__(self):
            self._state = 5
            self.detached = False

        def IsValid(self):
            return True

        def GetState(self):
            return self._state

        def ReadMemory(self, ptr, length, _err):
            if ptr == 0x1000:
                return raw_key
            if ptr == 0x2000:
                return salt
            if ptr == 0x7FFF0008 and length == 4:
                return struct.pack("<I", 256000)
            raise AssertionError(f"unexpected read {ptr:#x} len={length}")

        def Continue(self):
            regs = {"rsi": 0x1000, "rdx": 32, "rcx": 0x2000, "r8": 16, "rsp": 0x7FFF0000}
            t = MagicMock()
            t.GetProcess.return_value = self
            f = MagicMock()
            f.GetThread.return_value = t
            f.FindRegister.side_effect = lambda name: FakeReg(regs[name])
            assert cap_mod.pbkdf_callback(f, None, None) is True
            return FakeSBError()

        def Detach(self):
            self.detached = True
            self._state = 9

    px = FakeProcX86()
    tgt = MagicMock()
    tgt.GetTriple.return_value = "x86_64-apple-macosx14.0.0"
    bp = MagicMock()
    bp.IsValid.return_value = True
    bp.GetID.return_value = 1
    bp.GetNumLocations.return_value = 0
    tgt.BreakpointCreateByName.return_value = bp
    tgt.GetProcess.return_value = px
    dbg = MagicMock()
    dbg.GetSelectedTarget.return_value = tgt

    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    cap_mod.setup(dbg, "", None, {})
    assert f"WXKEY|1|256000|{raw_key.hex()}|{salt.hex()}" in out.getvalue()
    assert px.detached is True


def test_prepare_heals_previously_deep_damaged_nested_helper_but_skips_official_helper(tmp_path: Path):
    import plistlib

    mod = _load_wx_key_module()
    app = tmp_path / "WeChat.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "MacOS" / "WeChat").write_bytes(b"\xcf\xfa\xed\xfe" + b"1" * 32)
    (app / "Contents" / "Info.plist").write_bytes(
        plistlib.dumps({"CFBundleShortVersionString": "4.2.1", "CFBundleExecutable": "WeChat"})
    )

    damaged_helper = app / "Contents" / "Frameworks" / "WeChatAppEx.app"
    (damaged_helper / "Contents" / "MacOS").mkdir(parents=True)
    (damaged_helper / "Contents" / "MacOS" / "WeChatAppEx").write_bytes(b"\xcf\xfa\xed\xfe" + b"2" * 32)
    (damaged_helper / "Contents" / "Info.plist").write_bytes(
        plistlib.dumps({"CFBundleExecutable": "WeChatAppEx"})
    )

    official_helper = app / "Contents" / "Frameworks" / "OfficialHelper.app"
    (official_helper / "Contents" / "MacOS").mkdir(parents=True)
    (official_helper / "Contents" / "MacOS" / "OfficialHelper").write_bytes(b"\xcf\xfa\xed\xfe" + b"3" * 32)

    toxic_ent = plistlib.dumps(
        {
            "com.apple.security.app-sandbox": True,
            "com.apple.developer.team-identifier": "5A4RE8SF68",
        }
    ).decode("utf-8")

    signed_targets: list[str] = []
    outer_dv = 0

    def runner(cmd, **_kw):
        nonlocal outer_dv
        target = cmd[-1]
        if cmd[:2] == ["xcrun", "--find"]:
            return subprocess.CompletedProcess(cmd, 0, "/usr/bin/lldb\n", "")
        if cmd[:2] == ["codesign", "-dv"]:
            if target == str(damaged_helper):
                return subprocess.CompletedProcess(cmd, 0, "", "Signature=adhoc\nflags=0x2(adhoc)\n")
            if target == str(official_helper):
                return subprocess.CompletedProcess(cmd, 0, "", "Authority=Developer ID Application: Tencent\n")
            outer_dv += 1
            if outer_dv == 1:
                return subprocess.CompletedProcess(cmd, 0, "", "flags=0x10000(runtime)\n")
            return subprocess.CompletedProcess(cmd, 0, "", "Signature=adhoc\nflags=0x2(adhoc)\n")
        if cmd[:3] == ["codesign", "-d", "--entitlements"]:
            return subprocess.CompletedProcess(cmd, 0, "", toxic_ent)
        if cmd[:2] in (["pgrep", "-x"], ["pgrep", "-f"]):
            return subprocess.CompletedProcess(cmd, 1, "", "")
        if "codesign" in cmd and "--sign" in cmd:
            signed_targets.append(target)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    res = mod.prepare_wechat_for_lldb(app, runner=runner, interactive=False)
    assert res["ok"] is True
    assert str(damaged_helper) in signed_targets
    assert str(official_helper) not in signed_targets
    assert signed_targets[-1] == str(app)
