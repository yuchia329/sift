"""Decrypting files of an encrypted Finder (iTunes) backup of an iPhone, on the owner's Mac.

The format, as documented by Apple's iOS Security Guide and the open iphone-dataprotection
work:

- Manifest.plist holds the backup keybag (BackupKeyBag) and the wrapped key of Manifest.db
  (ManifestKey: a 4-byte little-endian protection class, then the wrapped key).
- The keybag is a list of tag/length/value records. Its first UUID is the keybag's own; each
  later UUID starts a class key (CLAS, WRAP, WPKY, …).
- The password key is PBKDF2-HMAC-SHA256 over the password (DPSL salt, DPIC rounds), then
  PBKDF2-HMAC-SHA1 over that (SALT, ITER rounds). Each class key wrapped with it (WRAP bit 2)
  is unwrapped with AES key wrap (RFC 3394); a failed unwrap means a wrong password.
- Manifest.db and every file are AES-256-CBC with a zero IV. A file's own key sits in the
  Files row's `file` blob (an NSKeyedArchiver plist): EncryptionKey (4-byte class, then the
  wrapped key), ProtectionClass, and Size, the plaintext length.

Only reading happens here: nothing is written to the backup. The password and keys stay in
memory and are never logged or printed.
"""

from __future__ import annotations

import hashlib
import plistlib
from dataclasses import dataclass
from typing import Any

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.keywrap import InvalidUnwrap, aes_key_unwrap

WRAP_PASSCODE = 2
BLOCK = 16
_ZERO_IV = b"\x00" * BLOCK
_CLASS_KEY_TAGS = frozenset({"CLAS", "WRAP", "WPKY", "KTYP", "PBKY"})
# Bounds on the rounds a keybag may ask for, so a damaged one cannot hang the check.
MAX_DPIC = 20_000_000
MAX_ITER = 1_000_000


class BackupCryptoError(Exception):
    pass


class WrongPassword(BackupCryptoError):
    pass


@dataclass(frozen=True, slots=True)
class FileInfo:
    size: int | None
    protection_class: int | None
    wrapped_key: bytes | None


def _records(data: bytes) -> list[tuple[str, bytes]]:
    records: list[tuple[str, bytes]] = []
    i = 0
    while i + 8 <= len(data):
        tag = data[i : i + 4].decode("ascii", errors="replace")
        length = int.from_bytes(data[i + 4 : i + 8], "big")
        records.append((tag, data[i + 8 : i + 8 + length]))
        i += 8 + length
    return records


def parse_keybag(data: bytes) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The keybag's own attributes and its class keys."""
    attributes: dict[str, Any] = {}
    class_keys: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for tag, raw in _records(data):
        value: Any = int.from_bytes(raw, "big") if len(raw) == 4 else raw
        if tag == "UUID":
            if "UUID" not in attributes:
                attributes["UUID"] = raw
            else:
                current = {"UUID": raw}
                class_keys.append(current)
        elif current is not None and tag in _CLASS_KEY_TAGS:
            current[tag] = value
        else:
            attributes[tag] = value
    return attributes, class_keys


def password_key(attributes: dict[str, Any], password: bytes) -> bytes:
    dpic, rounds = attributes.get("DPIC", 0), attributes.get("ITER", 0)
    if not isinstance(dpic, int) or not isinstance(rounds, int):
        raise BackupCryptoError("the backup keybag has unreadable round counts")
    if dpic > MAX_DPIC or rounds > MAX_ITER:
        raise BackupCryptoError("the backup keybag asks for an unsafe number of rounds")
    key = password
    if "DPSL" in attributes and "DPIC" in attributes:
        key = hashlib.pbkdf2_hmac("sha256", key, attributes["DPSL"], attributes["DPIC"], 32)
    try:
        return hashlib.pbkdf2_hmac("sha1", key, attributes["SALT"], attributes["ITER"], 32)
    except KeyError as exc:
        raise BackupCryptoError("the backup keybag has no password salt") from exc


class BackupKeys:
    """The class keys of an unlocked backup keybag."""

    def __init__(self, class_keys: dict[int, bytes]) -> None:
        self._class_keys = class_keys

    @classmethod
    def unlock(cls, keybag: bytes, password: str) -> BackupKeys:
        attributes, entries = parse_keybag(keybag)
        key = password_key(attributes, password.encode())
        unwrapped: dict[int, bytes] = {}
        for entry in entries:
            if not entry.get("WRAP", 0) & WRAP_PASSCODE or "WPKY" not in entry:
                continue
            try:
                unwrapped[entry["CLAS"]] = aes_key_unwrap(key, entry["WPKY"])
            except InvalidUnwrap as exc:
                raise WrongPassword("wrong backup password") from exc
        if not unwrapped:
            raise BackupCryptoError("the backup keybag has no password-protected keys")
        return cls(unwrapped)

    def unwrap(self, protection_class: int, wrapped: bytes) -> bytes:
        try:
            return aes_key_unwrap(self._class_keys[protection_class], wrapped)
        except KeyError as exc:
            raise BackupCryptoError(f"no key for protection class {protection_class}") from exc
        except InvalidUnwrap as exc:
            raise BackupCryptoError("a file key did not unwrap") from exc

    def manifest_key(self, manifest_key: bytes) -> bytes:
        if len(manifest_key) <= 4:
            raise BackupCryptoError("the backup has no Manifest.db key")
        return self.unwrap(int.from_bytes(manifest_key[:4], "little"), manifest_key[4:])


def decrypt(key: bytes, data: bytes, *, size: int | None = None) -> bytes:
    """A whole file's plaintext, with its PKCS#7 padding removed.

    Should the padding not check out, the recorded size (from the Files row) cuts it instead.
    """
    usable = len(data) - len(data) % BLOCK
    decryptor = Cipher(algorithms.AES(key), modes.CBC(_ZERO_IV)).decryptor()
    plain = decryptor.update(data[:usable]) + decryptor.finalize()
    pad = plain[-1] if plain else 0
    if 1 <= pad <= BLOCK and plain.endswith(bytes([pad]) * pad):
        return plain[:-pad]
    if size is not None and 0 <= size <= len(plain):
        return plain[:size]
    return plain


def decrypt_head(key: bytes, first_block: bytes) -> bytes:
    """The first 16 bytes of a file's plaintext, from its first 16 encrypted bytes."""
    if len(first_block) < BLOCK:
        return b""
    decryptor = Cipher(algorithms.AES(key), modes.CBC(_ZERO_IV)).decryptor()
    return decryptor.update(first_block[:BLOCK])


def file_info(blob: bytes | None) -> FileInfo:
    """Size, protection class and wrapped key from a Files row's NSKeyedArchiver blob."""
    if not blob:
        return FileInfo(None, None, None)
    try:
        archive = plistlib.loads(blob)
        objects = archive["$objects"]
        root = objects[archive["$top"]["root"].data]
    except (plistlib.InvalidFileException, KeyError, IndexError, AttributeError, TypeError):
        return FileInfo(None, None, None)
    if not isinstance(root, dict):
        return FileInfo(None, None, None)
    wrapped = None
    key_ref = root.get("EncryptionKey")
    if isinstance(key_ref, plistlib.UID):
        key_obj = objects[key_ref.data]
        raw = key_obj.get("NS.data") if isinstance(key_obj, dict) else key_obj
        if isinstance(raw, bytes) and len(raw) > 4:
            wrapped = raw[4:]
    size = root.get("Size")
    protection = root.get("ProtectionClass")
    return FileInfo(
        size=size if isinstance(size, int) else None,
        protection_class=protection if isinstance(protection, int) else None,
        wrapped_key=wrapped,
    )
