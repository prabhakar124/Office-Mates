"""Object storage for uploaded files, through the S3 API.

One implementation, ``S3ObjectStore`` (boto3), for both places files live:

* locally, SeaweedFS from Docker Compose: set ``OM_S3_ENDPOINT_URL`` and the keys;
* on AWS (later), S3 itself: leave the endpoint and keys unset, and boto3 takes
  credentials from the server's IAM role. No code changes.

boto3 is synchronous, so every call runs in a worker thread and never blocks the event
loop. Keys are built only from ids (``document_key``), never from a filename, so a file
name cannot steer where data is written, and every key starts with its tenant.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import uuid
from functools import lru_cache
from typing import Any, Protocol

import boto3
import structlog
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from officemates.core.config import Settings, get_settings
from officemates.core.errors import AppError
from officemates.core.health import CheckFn

log = structlog.get_logger(__name__)


class StorageUnavailableError(AppError):
    """Storage could not be reached or refused the request. Usually temporary."""

    status = 503
    code = "storage-unavailable"
    title = "File storage is unavailable"


class ObjectNotFoundError(Exception):
    """The key does not exist (a programming or data error, never a client one)."""


class StorageNotConfiguredError(StorageUnavailableError):
    title = "File storage is not configured"


class ObjectStore(Protocol):
    async def put(self, key: str, data: bytes, *, content_type: str) -> None: ...
    async def get(self, key: str) -> bytes: ...
    async def delete(self, key: str) -> None: ...


def document_key(tenant_id: uuid.UUID, document_id: uuid.UUID, version_id: uuid.UUID) -> str:
    return f"tenant/{tenant_id}/documents/{document_id}/{version_id}"


class S3ObjectStore:
    def __init__(self, client: Any, bucket: str) -> None:
        self._client = client
        self._bucket = bucket

    @classmethod
    def from_settings(cls, settings: Settings) -> S3ObjectStore:
        if not settings.s3_bucket:
            raise StorageNotConfiguredError("OM_S3_BUCKET is not set")
        client = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url,
            region_name=settings.s3_region,
            aws_access_key_id=(
                settings.s3_access_key_id.get_secret_value() if settings.s3_access_key_id else None
            ),
            aws_secret_access_key=(
                settings.s3_secret_access_key.get_secret_value()
                if settings.s3_secret_access_key
                else None
            ),
            config=Config(
                signature_version="s3v4",
                # Path-style URLs work with SeaweedFS and with AWS alike.
                s3={"addressing_style": "path"},
                retries={"max_attempts": 3, "mode": "standard"},
                connect_timeout=5,
                read_timeout=60,
            ),
        )
        return cls(client, settings.s3_bucket)

    async def _call(self, operation: str, **kwargs: Any) -> Any:
        try:
            return await asyncio.to_thread(getattr(self._client, operation), **kwargs)
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code in {"NoSuchKey", "404", "NotFound"}:
                raise ObjectNotFoundError(kwargs.get("Key", "")) from exc
            log.warning("storage.error", operation=operation, error_code=code)
            raise StorageUnavailableError from exc
        except BotoCoreError as exc:  # connection refused, timeouts, bad endpoint
            log.warning("storage.unreachable", operation=operation, error=type(exc).__name__)
            raise StorageUnavailableError from exc

    async def put(self, key: str, data: bytes, *, content_type: str) -> None:
        digest = base64.b64encode(hashlib.sha256(data).digest()).decode()
        await self._call(
            "put_object",
            Bucket=self._bucket,
            Key=key,
            Body=data,
            ContentType=content_type,
            ChecksumSHA256=digest,  # the store verifies the bytes it received
        )

    async def get(self, key: str) -> bytes:
        response = await self._call("get_object", Bucket=self._bucket, Key=key)
        body = response["Body"]
        try:
            data: bytes = await asyncio.to_thread(body.read)
        finally:
            body.close()
        return data

    async def delete(self, key: str) -> None:
        await self._call("delete_object", Bucket=self._bucket, Key=key)

    def readiness_check(self) -> CheckFn:
        async def check() -> None:
            await self._call("head_bucket", Bucket=self._bucket)

        return check


@lru_cache
def get_object_store() -> ObjectStore:
    """This process's store (the worker's; the API keeps its own on ``app.state``)."""
    return S3ObjectStore.from_settings(get_settings())
