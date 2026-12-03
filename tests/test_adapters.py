"""Unit tests for driven adapters using in-memory transports and fakes (no mock.patch)."""

from collections.abc import AsyncGenerator
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from dataclasses import field
from typing import Any

import httpx
import pytest

from qdrant_operator.domain import CredentialsSecretRef
from qdrant_operator.domain import QdrantNode
from qdrant_operator.domain import S3Credentials
from qdrant_operator.domain import S3StorageSpec
from qdrant_operator.helm_adapter import HelmAdapter
from qdrant_operator.helm_adapter import HelmError
from qdrant_operator.qdrant_adapter import QdrantAdapter
from qdrant_operator.s3_adapter import ChunkReader
from qdrant_operator.s3_adapter import S3Adapter


async def test_qdrant_adapter_ready_catches_transport_errors_and_reuses_pooled_client() -> None:
    calls = 0

    def fail_connect(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    def ok_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if request.url.path == "/readyz":
            return httpx.Response(200, text="ok")
        return httpx.Response(200, json={"result": {"collections": [{"name": "docs"}]}})

    node = QdrantNode("http://qdrant.local:6333", api_key="secret")

    offline = QdrantAdapter(transport=httpx.MockTransport(fail_connect))
    assert await offline.ready(node) is False

    online = QdrantAdapter(pooled=True, transport=httpx.MockTransport(ok_handler))
    try:
        assert await online.ready(node) is True
        assert await online.list_collections(node) == ["docs"]
        assert len(online.clients) == 1
        assert calls == 2
    finally:
        await online.close()
    assert online.clients == {}


async def test_chunk_reader_handles_sized_and_full_reads() -> None:
    async def source() -> AsyncIterator[bytes]:
        yield b"hello "
        yield b"world!"

    reader = ChunkReader(source(), bytearray())
    assert await reader.read(5) == b"hello"
    assert await reader.read(-1) == b" world!"
    assert await reader.read(4) == b""
    assert reader.total == 12


@dataclass
class FakeS3Client:
    pages: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    delete_response: dict[str, Any] = field(default_factory=dict[str, Any])
    upload_error: Exception | None = None

    def get_paginator(self, _: str) -> "FakePaginator":
        return FakePaginator(self.pages)

    async def delete_objects(self, **_: Any) -> dict[str, Any]:
        return self.delete_response

    async def upload_fileobj(self, reader: Any, *_: Any, **__: Any) -> None:
        await reader.read(6)
        if self.upload_error is not None:
            raise self.upload_error


@dataclass
class FakePaginator:
    pages: list[dict[str, Any]]

    async def paginate(self, **_: Any) -> AsyncIterator[dict[str, Any]]:
        for page in self.pages:
            yield page


@dataclass
class StubS3Adapter(S3Adapter):
    fake_client: FakeS3Client = field(default_factory=FakeS3Client)

    @asynccontextmanager
    async def client(
        self, storage: S3StorageSpec, credentials: S3Credentials
    ) -> AsyncGenerator[Any]:
        del storage, credentials
        yield self.fake_client


async def test_s3_adapter_rejects_empty_prefix_raises_on_delete_errors_and_closes_stream() -> None:
    storage = S3StorageSpec(
        bucket="backups",
        credentials_secret_ref=CredentialsSecretRef("creds", "ns"),
    )
    creds = S3Credentials("ak", "sk")

    adapter = StubS3Adapter(
        fake_client=FakeS3Client(
            pages=[{"Contents": [{"Key": "p/a"}, {"Key": "p/b"}]}],
            delete_response={"Errors": [{"Key": "p/b", "Message": "AccessDenied"}]},
        )
    )
    with pytest.raises(ValueError, match="empty S3 prefix"):
        await adapter.delete_prefix(storage, creds, "///")
    with pytest.raises(RuntimeError, match="AccessDenied"):
        await adapter.delete_prefix(storage, creds, "p")

    closed = False

    async def stream() -> AsyncIterator[bytes]:
        nonlocal closed
        try:
            yield b"part-1"
            yield b"part-2"
        finally:
            closed = True

    failing_upload = StubS3Adapter(fake_client=FakeS3Client(upload_error=RuntimeError("boom")))
    with pytest.raises(RuntimeError, match="boom"):
        await failing_upload.upload_stream(storage, creds, "p/file", stream())
    assert closed is True


@dataclass
class RecordingHelmAdapter(HelmAdapter):
    responses: dict[tuple[str, ...], str | Exception] = field(
        default_factory=dict[tuple[str, ...], str | Exception]
    )
    commands: list[tuple[str, ...]] = field(default_factory=list[tuple[str, ...]])

    async def run(self, *args: str, stdin: bytes | None = None) -> str:
        del stdin
        self.commands.append(args)
        outcome = self.responses.get(args, "")
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


async def test_helm_adapter_distinguishes_not_found_and_recovers_pending_states() -> None:
    status_cmd = ("status", "qdrant-db", "--namespace", "ns", "--output", "json")

    absent = RecordingHelmAdapter(
        responses={status_cmd: HelmError("helm status failed: Error: release: not found")}
    )
    assert await absent.release_status("qdrant-db", "ns") == ""

    broken = RecordingHelmAdapter(
        responses={status_cmd: HelmError("helm status failed: connection refused")}
    )
    with pytest.raises(HelmError, match="connection refused"):
        await broken.release_status("qdrant-db", "ns")

    pending_install = RecordingHelmAdapter(
        responses={status_cmd: '{"info": {"status": "pending-install"}}'}
    )
    await pending_install.recover_pending("qdrant-db", "ns")
    assert pending_install.commands[-1] == ("uninstall", "qdrant-db", "--namespace", "ns")

    pending_upgrade = RecordingHelmAdapter(
        responses={status_cmd: '{"info": {"status": "pending-upgrade"}}'}
    )
    await pending_upgrade.recover_pending("qdrant-db", "ns")
    assert pending_upgrade.commands[-1] == ("rollback", "qdrant-db", "--namespace", "ns")

    assert HelmAdapter(chart="oci://mirror/qdrant", repo="https://example").repo_args() == []
    assert HelmAdapter(chart="qdrant", repo="").repo_args() == []
    assert HelmAdapter().repo_args() == ["--repo", "https://qdrant.github.io/qdrant-helm"]
