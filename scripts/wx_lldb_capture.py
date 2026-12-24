"""LLDB helper script for capturing macOS WeChat 4.1.7+ / 4.2.x+ SQLCipher raw key.

Hooks CommonCrypto's `CCKeyDerivationPBKDF` on Apple Silicon (arm64) during WeChat startup
without disabling SIP. Machine-readable output is consumed strictly locally by `wx_key_macos_42.py`
and must never be printed or uploaded to any remote server.
"""
from __future__ import annotations

import binascii
import os

import lldb

CALL_COUNT = 0
MODULE_NAME = __name__
EXPECTED_SALTS = {
    value.strip().lower()
    for value in os.environ.get("WECHAT_AGENT_EXPECTED_SALTS", "").split(",")
    if value.strip()
}


def _reg(frame, name: str) -> int:
    return frame.FindRegister(name).GetValueAsUnsigned()


def pbkdf_callback(frame, _bp_loc, _dict) -> bool:
    global CALL_COUNT
    CALL_COUNT += 1
    process = frame.GetThread().GetProcess()

    # arm64 ABI for CCKeyDerivationPBKDF:
    # x0=algorithm, x1=password, x2=passwordLen, x3=salt, x4=saltLen, x5=PRF, x6=rounds
    pwd_ptr, pwd_len = _reg(frame, "x1"), _reg(frame, "x2")
    salt_ptr, salt_len = _reg(frame, "x3"), _reg(frame, "x4")
    rounds = _reg(frame, "x6")

    if not (0 < pwd_len <= 128 and 0 < salt_len <= 128):
        return False

    error = lldb.SBError()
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

    # When salt matches an existing on-disk DB header, pause so controller can detach immediately.
    # When EXPECTED_SALTS is empty or user logs into a brand-new account creating DBs for the first
    # time, let WeChat continue running so page 1 / WAL is flushed to disk for HMAC verification.
    if EXPECTED_SALTS and salt_hex in EXPECTED_SALTS:
        print(f"WXSTOP|{CALL_COUNT}", flush=True)
        return True
    return False


def setup(debugger, _command, _result, _internal_dict) -> None:
    target = debugger.GetSelectedTarget()
    bp = target.BreakpointCreateByName("CCKeyDerivationPBKDF")
    if not bp.IsValid() or bp.GetNumLocations() == 0:
        print("WXERR|BREAKPOINT_NOT_FOUND|CCKeyDerivationPBKDF", flush=True)
        process = target.GetProcess()
        if process.IsValid():
            process.Detach()
        return
    bp.SetScriptCallbackFunction(f"{MODULE_NAME}.pbkdf_callback")
    print(f"WXREADY|{bp.GetID()}|{bp.GetNumLocations()}", flush=True)
    target.GetProcess().Continue()


def __lldb_init_module(debugger, _internal_dict) -> None:
    debugger.HandleCommand(f"command script add -f {MODULE_NAME}.setup capture_keys")
