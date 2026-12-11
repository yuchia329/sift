"""Where media originals are kept: S3, or a local folder (development and tests).

Originals are stored as they are, in a private bucket (the owner's choice: no encryption by
SIFT; S3 encrypts at rest). boto3 finds credentials the usual way: an access key in
/etc/sift/sync.env, or the instance's role. Either should allow only s3:PutObject,
s3:GetObject and s3:DeleteObject on the SIFT prefix of one bucket (docs/media.md).
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Protocol

from ..logs import log_fields

logger = logging.getLogger(__name__)


class ObjectStoreError(Exception):
    """Storage failed. The message is short and fixed: never a server response."""


class ObjectStore(Protocol):
    def put(self, key: str, data: bytes, content_type: str | None = None) -> None: ...

    def get(self, key: str) -> bytes: ...

    def delete(self, key: str) -> None: ...

    def exists(self, key: str) -> bool: ...


class LocalObjectStore:
    """Objects as files under one folder (keys are relative paths)."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def _path(self, key: str) -> Path:
        path = (self.root / key).resolve()
        if self.root.resolve() not in path.parents:
            raise ObjectStoreError("object key outside the store")
        return path

    def put(self, key: str, data: bytes, content_type: str | None = None) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_suffix(".part")
        tmp.write_bytes(data)
        tmp.replace(path)

    def get(self, key: str) -> bytes:
        try:
            return self._path(key).read_bytes()
        except FileNotFoundError:
            raise ObjectStoreError("no such object") from None

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)

    def exists(self, key: str) -> bool:
        return self._path(key).exists()

    def size(self, key: str) -> int | None:
        try:
            return self._path(key).stat().st_size
        except FileNotFoundError:
            return None


# Originals of the owner's photo library: rarely read (the iPhone opens them from iCloud).
PHOTO_STORAGE_CLASS = "GLACIER_IR"


class S3ObjectStore:
    def __init__(self, bucket: str, *, prefix: str = "", region: str | None = None) -> None:
        import boto3  # only the sync side needs it

        self.bucket = bucket
        self.prefix = prefix
        self._client: Any = boto3.client("s3", region_name=region or None)

    def put(self, key: str, data: bytes, content_type: str | None = None) -> None:
        try:
            self._client.put_object(
                Bucket=self.bucket,
                Key=self.prefix + key,
                Body=data,
                ContentType=content_type or "application/octet-stream",
            )
        except Exception as exc:
            logger.warning("s3 put failed", extra=log_fields(error=type(exc).__name__))
            raise ObjectStoreError(f"S3 upload failed ({type(exc).__name__})") from None

    def get(self, key: str) -> bytes:
        try:
            response = self._client.get_object(Bucket=self.bucket, Key=self.prefix + key)
            return response["Body"].read()
        except Exception as exc:
            raise ObjectStoreError(f"S3 download failed ({type(exc).__name__})") from None

    def delete(self, key: str) -> None:
        try:
            self._client.delete_object(Bucket=self.bucket, Key=self.prefix + key)
        except Exception as exc:
            raise ObjectStoreError(f"S3 delete failed ({type(exc).__name__})") from None

    def exists(self, key: str) -> bool:
        try:
            self._client.head_object(Bucket=self.bucket, Key=self.prefix + key)
        except Exception as exc:
            if getattr(exc, "response", {}).get("Error", {}).get("Code") in ("404", "NoSuchKey"):
                return False
            raise ObjectStoreError(f"S3 check failed ({type(exc).__name__})") from None
        return True

    def size(self, key: str) -> int | None:
        """The object's size, or None when it is not there."""
        try:
            response = self._client.head_object(Bucket=self.bucket, Key=self.prefix + key)
        except Exception as exc:
            if getattr(exc, "response", {}).get("Error", {}).get("Code") in ("404", "NoSuchKey"):
                return None
            raise ObjectStoreError(f"S3 check failed ({type(exc).__name__})") from None
        return int(response.get("ContentLength", 0))

    def presign_put(
        self, key: str, sha256: str, size: int, expires_s: int
    ) -> tuple[str, dict[str, str]]:
        """A URL that lets the owner's Mac upload one original straight to the bucket, and the
        headers it must send. S3 accepts only a body with this SHA-256 and length, so the URL
        cannot store anything else; it ends after `expires_s` seconds."""
        import base64

        checksum = base64.b64encode(bytes.fromhex(sha256)).decode()
        try:
            url = self._client.generate_presigned_url(
                "put_object",
                Params={
                    "Bucket": self.bucket,
                    "Key": self.prefix + key,
                    "ChecksumSHA256": checksum,
                    "ContentLength": size,
                    "StorageClass": PHOTO_STORAGE_CLASS,
                },
                ExpiresIn=expires_s,
            )
        except Exception as exc:
            raise ObjectStoreError(f"S3 presign failed ({type(exc).__name__})") from None
        headers = {
            "x-amz-checksum-sha256": checksum,
            "x-amz-storage-class": PHOTO_STORAGE_CLASS,
            "Content-Length": str(size),
        }
        return url, headers
