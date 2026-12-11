"""Encrypted storage for integration credentials (OAuth refresh tokens, app passwords).

One file, `<data_dir>/sync/credentials.enc`, encrypted with AES-256-GCM. The key comes from
SIFT_SECRETS_KEY, which lives only in /etc/sift/sync.env (root, 0600): the sync job and the
connect command get it, the web service does not (and its systemd unit cannot even read
`<data_dir>/sync`). A copy of /var/lib/sift (a backup, a disk snapshot) therefore holds no
usable credentials.

Moving the key to AWS KMS later changes only where `parse_key` gets its 32 bytes.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import secrets
import tempfile
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_AAD = b"sift-credentials-v1"
_FORMAT_VERSION = 1


class SecretsUnavailable(Exception):
    """No key configured, or the key does not open the file."""


def generate_key() -> str:
    return base64.b64encode(secrets.token_bytes(32)).decode()


def parse_key(value: str | None) -> bytes:
    if not value or not value.strip():
        raise SecretsUnavailable(
            "SIFT_SECRETS_KEY is not set. Generate one with `python -m sift_agent gen-key`"
            " and put it in /etc/sift/sync.env."
        )
    try:
        key = base64.b64decode(value.strip(), validate=True)
    except (binascii.Error, ValueError):
        key = b""
    if len(key) != 32:
        raise SecretsUnavailable("SIFT_SECRETS_KEY must be 32 random bytes, base64-encoded.")
    return key


class SecretStore:
    def __init__(self, path: Path, key: bytes) -> None:
        self._path = path
        self._aead = AESGCM(key)

    def get(self, name: str) -> dict[str, Any] | None:
        value = self._load().get(name)
        return value if isinstance(value, dict) else None

    def put(self, name: str, value: dict[str, Any]) -> None:
        data = self._load()
        data[name] = value
        self._save(data)

    def delete(self, name: str) -> bool:
        data = self._load()
        if name not in data:
            return False
        del data[name]
        self._save(data)
        return True

    def names(self) -> list[str]:
        return sorted(self._load())

    def _load(self) -> dict[str, Any]:
        try:
            envelope = json.loads(self._path.read_text())
        except FileNotFoundError:
            return {}
        try:
            nonce = base64.b64decode(envelope["nonce"])
            ciphertext = base64.b64decode(envelope["ct"])
            plain = self._aead.decrypt(nonce, ciphertext, _AAD)
        except (InvalidTag, KeyError, ValueError, TypeError) as exc:
            raise SecretsUnavailable(
                f"{self._path} cannot be decrypted with SIFT_SECRETS_KEY (wrong key?)"
            ) from exc
        data = json.loads(plain)
        return data if isinstance(data, dict) else {}

    def _save(self, data: dict[str, Any]) -> None:
        nonce = os.urandom(12)
        ciphertext = self._aead.encrypt(nonce, json.dumps(data).encode(), _AAD)
        envelope = {
            "v": _FORMAT_VERSION,
            "nonce": base64.b64encode(nonce).decode(),
            "ct": base64.b64encode(ciphertext).decode(),
        }
        self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=".credentials-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(envelope, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self._path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
