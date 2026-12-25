"""LLDB helper script for capturing macOS WeChat 4.1.7+ / 4.2.x+ SQLCipher raw key.

Supports both Apple Silicon (arm64) and Intel (x86_64) CommonCrypto `CCKeyDerivationPBKDF`
without disabling SIP. Runs in synchronous LLDB mode (`SetAsync(False)`) with an async-interrupt
watchdog so `/usr/bin/lldb` waits for user login and detaches cleanly via `SBProcess.Detach()`.
"""
from __future__ import annotations

import binascii
import hashlib
import hmac
import json
import os
import struct
import threading
import time

import lldb

PAGE_SIZE = 4096
SALT_SIZE = 16
HMAC_SIZE = 64

CALL_COUNT = 0
MATCHED_VALID_KEY = False
IS_X86_64 = False
MODULE_NAME = __name__

EXPECTED_SALTS = {
    value.strip().lower()
    for value in os.environ.get("WECHAT_AGENT_EXPECTED_SALTS", "").split(",")
    if value.strip()
}
CANDIDATES_FILE = os.environ.get("WECHAT_AGENT_CANDIDATES_FILE", "").strip()
STOP_FILE = os.environ.get("WECHAT_AGENT_STOP_FILE", "").strip()
try:
    CAPTURE_TIMEOUT = max(5.0, float(os.environ.get("WECHAT_AGENT_CAPTURE_TIMEOUT", "180")))
except ValueError:
    CAPTURE_TIMEOUT = 180.0


def _load_candidate_pages() -> dict[str, list[bytes]]:
    by_salt: dict[str, list[bytes]] = {}
    if not CANDIDATES_FILE or not os.path.isfile(CANDIDATES_FILE):
        return by_salt
    try:
        with open(CANDIDATES_FILE, "r", encoding="utf-8") as fp:
            items = json.load(fp)
        if not isinstance(items, list):
            return by_salt
        for item in items:
            if not isinstance(item, dict):
                continue
            salt_hex = str(item.get("salt") or "").strip().lower()
            p1_hex = str(item.get("page1_hex") or "").strip()
            if len(salt_hex) == SALT_SIZE * 2 and len(p1_hex) == PAGE_SIZE * 2:
                by_salt.setdefault(salt_hex, []).append(bytes.fromhex(p1_hex))
    except Exception:
        return {}
    return by_salt


CANDIDATE_PAGES = _load_candidate_pages()


def _validate_raw_key_page1(raw_key: bytes, page1: bytes) -> bool:
    if len(raw_key) != 32 or len(page1) != PAGE_SIZE:
        return False
    salt = page1[:SALT_SIZE]
    enc_key = hashlib.pbkdf2_hmac("sha512", raw_key, salt, 256000, dklen=32)
    mac_salt = bytes(b ^ 0x3A for b in salt)
    mac_key = hashlib.pbkdf2_hmac("sha512", enc_key, mac_salt, 2, dklen=32)
    mac_data = page1[SALT_SIZE : PAGE_SIZE - HMAC_SIZE] + struct.pack("<I", 1)
    expected = hmac.new(mac_key, mac_data, hashlib.sha512).digest()
    return hmac.compare_digest(expected, page1[-HMAC_SIZE:])


def _reg(frame, name: str) -> int:
    return frame.FindRegister(name).GetValueAsUnsigned()


def pbkdf_callback(frame, _bp_loc, _dict) -> bool:
    global CALL_COUNT, MATCHED_VALID_KEY
    CALL_COUNT += 1
    process = frame.GetThread().GetProcess()
    error = lldb.SBError()

    if IS_X86_64:
        # x86_64 SysV ABI: rdi=alg, rsi=password, rdx=passwordLen, rcx=salt, r8=saltLen, r9=PRF, [rsp+8]=rounds
        pwd_ptr, pwd_len = _reg(frame, "rsi"), _reg(frame, "rdx")
        salt_ptr, salt_len = _reg(frame, "rcx"), _reg(frame, "r8")
        rsp = _reg(frame, "rsp")
        rounds_raw = process.ReadMemory(rsp + 8, 4, error)
        if not error.Success() or len(rounds_raw) != 4:
            return False
        rounds = struct.unpack("<I", rounds_raw)[0]
    else:
        # arm64 ABI: x0=alg, x1=password, x2=passwordLen, x3=salt, x4=saltLen, x5=PRF, x6=rounds
        pwd_ptr, pwd_len = _reg(frame, "x1"), _reg(frame, "x2")
        salt_ptr, salt_len = _reg(frame, "x3"), _reg(frame, "x4")
        rounds = _reg(frame, "x6")

    if not (0 < pwd_len <= 128 and 0 < salt_len <= 128):
        return False

    password = process.ReadMemory(pwd_ptr, pwd_len, error)
    if not error.Success():
        return False
    salt = process.ReadMemory(salt_ptr, salt_len, error)
    if not error.Success():
        return False

    if rounds != 256000 or pwd_len != 32 or salt_len != 16:
        return False

    salt_hex = binascii.hexlify(salt).decode("ascii").lower()
    pwd_hex = binascii.hexlify(password).decode("ascii").lower()

    print(f"WXKEY|{CALL_COUNT}|{rounds}|{pwd_hex}|{salt_hex}", flush=True)

    for page1 in CANDIDATE_PAGES.get(salt_hex, []):
        if _validate_raw_key_page1(password, page1):
            MATCHED_VALID_KEY = True
            return True

    if STOP_FILE and os.path.exists(STOP_FILE):
        MATCHED_VALID_KEY = True
        return True

    return False


def setup(debugger, _command, _result, _internal_dict) -> None:
    global IS_X86_64
    target = debugger.GetSelectedTarget()
    triple = str(getattr(target, "GetTriple", lambda: "")() or "").lower()
    IS_X86_64 = "x86_64" in triple

    bp = target.BreakpointCreateByName("CCKeyDerivationPBKDF")
    if not bp.IsValid():
        print("WXERR|BREAKPOINT_INVALID|CCKeyDerivationPBKDF", flush=True)
        process = target.GetProcess()
        if process.IsValid():
            process.Detach()
        return

    bp.SetScriptCallbackFunction(f"{MODULE_NAME}.pbkdf_callback")
    print(f"WXREADY|{bp.GetID()}|{bp.GetNumLocations()}", flush=True)

    debugger.SetAsync(False)
    process = target.GetProcess()
    deadline = time.monotonic() + CAPTURE_TIMEOUT
    done_event = threading.Event()

    def _interrupt_watcher() -> None:
        while not done_event.wait(0.25):
            if MATCHED_VALID_KEY or time.monotonic() >= deadline or (STOP_FILE and os.path.exists(STOP_FILE)):
                interrupt_fn = getattr(process, "SendAsyncInterrupt", None)
                if callable(interrupt_fn):
                    try:
                        interrupt_fn()
                    except Exception:
                        pass
                break

    watcher = threading.Thread(target=_interrupt_watcher, name="wx_lldb_watchdog", daemon=True)
    watcher.start()
    try:
        while process.IsValid() and time.monotonic() < deadline:
            if MATCHED_VALID_KEY or (STOP_FILE and os.path.exists(STOP_FILE)):
                break
            err = process.Continue()
            state = process.GetState()
            if MATCHED_VALID_KEY or (STOP_FILE and os.path.exists(STOP_FILE)):
                break
            if state in (lldb.eStateExited, lldb.eStateCrashed, lldb.eStateDetached):
                print(f"WXEXIT|{state}", flush=True)
                return
            if not err.Success() and state != lldb.eStateStopped:
                break
    finally:
        done_event.set()

    if process.IsValid() and process.GetState() not in (lldb.eStateExited, lldb.eStateDetached):
        process.Detach()
        print("WXDETACHED|1", flush=True)


def __lldb_init_module(debugger, _internal_dict) -> None:
    debugger.HandleCommand(f"command script add -f {MODULE_NAME}.setup capture_keys")
