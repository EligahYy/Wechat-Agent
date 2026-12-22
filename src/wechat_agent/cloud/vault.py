"""Authenticated encrypted credential vault for Linux cloud containers (zero plaintext keys at rest)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets

from ..model.contracts import ModelCallError


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hashlib.sha256(enc_key + nonce + counter.to_bytes(4, "big")).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


class CloudEncryptedCredentialVault:
    """Drop-in `CredentialStore` replacement for headless Linux cloud servers (`CRM_MODE=cloud`)."""

    def __init__(self, vault_path: Path, secret_seed: str = "") -> None:
        self.vault_path = Path(vault_path)
        self._seed = (secret_seed or "").strip()

    def _resolve_master_secret(self) -> bytes:
        if self._seed:
            return self._seed.encode("utf-8")
        key_file = self.vault_path.parent / ".cloud_vault_master.key"
        key_file.parent.mkdir(parents=True, exist_ok=True)
        if key_file.is_file():
            raw = key_file.read_bytes().strip()
            if len(raw) >= 32:
                return raw
        generated = secrets.token_urlsafe(32).encode("utf-8")
        tmp = key_file.with_suffix(".tmp")
        tmp.write_bytes(generated)
        os.chmod(tmp, 0o600)
        os.replace(tmp, key_file)
        return generated

    def _derive_keys(self, salt: bytes) -> tuple[bytes, bytes]:
        master = self._resolve_master_secret()
        material = hashlib.pbkdf2_hmac("sha256", master, salt, 120_000, dklen=64)
        return material[:32], material[32:]

    def _load_map(self) -> dict[str, str]:
        if not self.vault_path.is_file():
            return {}
        try:
            env = json.loads(self.vault_path.read_text(encoding="utf-8"))
            salt = base64.b64decode(env["salt"])
            nonce = base64.b64decode(env["nonce"])
            ct = base64.b64decode(env["ct"])
            tag = base64.b64decode(env["tag"])
            enc_key, mac_key = self._derive_keys(salt)
            expected_tag = hmac.new(mac_key, salt + nonce + ct, hashlib.sha256).digest()
            if not hmac.compare_digest(tag, expected_tag):
                raise ModelCallError("credential_unavailable")
            ks = _keystream(enc_key, nonce, len(ct))
            pt = bytes(a ^ b for a, b in zip(ct, ks))
            parsed = json.loads(pt.decode("utf-8"))
            return parsed if isinstance(parsed, dict) else {}
        except ModelCallError:
            raise
        except Exception:
            raise ModelCallError("credential_unavailable") from None

    def _save_map(self, mapping: dict[str, str]) -> None:
        self.vault_path.parent.mkdir(parents=True, exist_ok=True)
        salt = secrets.token_bytes(16)
        nonce = secrets.token_bytes(16)
        enc_key, mac_key = self._derive_keys(salt)
        pt = json.dumps(mapping, ensure_ascii=False).encode("utf-8")
        ks = _keystream(enc_key, nonce, len(pt))
        ct = bytes(a ^ b for a, b in zip(pt, ks))
        tag = hmac.new(mac_key, salt + nonce + ct, hashlib.sha256).digest()
        envelope = {
            "v": 1,
            "salt": base64.b64encode(salt).decode("ascii"),
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "ct": base64.b64encode(ct).decode("ascii"),
            "tag": base64.b64encode(tag).decode("ascii"),
        }
        tmp = self.vault_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(envelope, indent=2) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.vault_path)

    def get(self, ref: str) -> str:
        mapping = self._load_map()
        val = mapping.get(ref)
        if not val:
            raise ModelCallError("credential_missing")
        return str(val)

    def set(self, ref: str, value: str) -> None:
        clean = (value or "").strip()
        if not clean:
            raise ModelCallError("credential_empty")
        mapping = self._load_map()
        mapping[ref] = clean
        self._save_map(mapping)
