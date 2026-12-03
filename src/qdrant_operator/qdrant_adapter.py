"""Qdrant REST API adapter with optional per-node httpx connection pooling."""

import ssl
from collections.abc import AsyncGenerator
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from dataclasses import field
from typing import Any

import httpx
from loguru import logger

from qdrant_operator.domain import JsonDict
from qdrant_operator.domain import QdrantNode
from qdrant_operator.domain import RestorePriority
from qdrant_operator.domain import Snapshot

STREAM_CHUNK_BYTES = 1024 * 1024
ClientKey = tuple[str, str | None, str | None]


@dataclass
class QdrantAdapter:
    timeout_seconds: float = 30.0
    write_timeout_seconds: float = 120.0
    snapshot_timeout_seconds: float = 3600.0
    pooled: bool = False
    max_clients: int = 64
    transport: httpx.AsyncBaseTransport | None = None
    clients: dict[ClientKey, httpx.AsyncClient] = field(
        default_factory=dict[ClientKey, httpx.AsyncClient]
    )

    def build_client(self, node: QdrantNode, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=node.url,
            headers={"api-key": node.api_key} if node.api_key else {},
            timeout=timeout,
            verify=self.ssl_context(node),
            transport=self.transport,
        )

    async def pooled_client(self, node: QdrantNode) -> httpx.AsyncClient:
        key = (node.url, node.api_key, node.ca_cert)
        existing = self.clients.get(key)
        if existing is not None:
            return existing
        if len(self.clients) >= self.max_clients:
            oldest_key = next(iter(self.clients))
            await self.clients.pop(oldest_key).aclose()
        created = self.build_client(node, self.timeout_seconds)
        self.clients[key] = created
        return created

    async def close(self) -> None:
        clients = list(self.clients.values())
        self.clients.clear()
        for http_client in clients:
            await http_client.aclose()

    @asynccontextmanager
    async def client(self, node: QdrantNode, timeout: float) -> AsyncGenerator[httpx.AsyncClient]:
        try:
            if self.pooled:
                yield await self.pooled_client(node)
                return
            async with self.build_client(node, timeout) as http_client:
                yield http_client
        except httpx.TransportError as error:
            raise ConnectionError(f"Qdrant at {node.url} is unreachable: {error}") from error

    @staticmethod
    def ssl_context(node: QdrantNode) -> ssl.SSLContext | bool:
        if not node.ca_cert:
            return True
        context = ssl.create_default_context()
        context.load_verify_locations(cadata=node.ca_cert)
        return context

    async def list_collections(self, node: QdrantNode) -> list[str]:
        async with self.client(node, self.timeout_seconds) as client:
            result = await self.result(client.get("/collections", timeout=self.timeout_seconds))
            return [c["name"] for c in result["collections"]]

    async def create_snapshot(self, node: QdrantNode, collection: str) -> Snapshot:
        async with self.client(node, self.snapshot_timeout_seconds) as client:
            result = await self.result(
                client.post(
                    f"/collections/{collection}/snapshots",
                    params={"wait": "true"},
                    timeout=self.snapshot_timeout_seconds,
                )
            )
        logger.info(
            "snapshot created", node=node.url, collection=collection, snapshot=result["name"]
        )
        return Snapshot(
            name=result["name"],
            collection=collection,
            size_bytes=result.get("size", 0),
            checksum=result.get("checksum"),
        )

    async def stream_snapshot(
        self, node: QdrantNode, collection: str, snapshot_name: str
    ) -> AsyncIterator[bytes]:
        path = f"/collections/{collection}/snapshots/{snapshot_name}"
        async with (
            self.client(node, self.snapshot_timeout_seconds) as client,
            client.stream("GET", path, timeout=self.snapshot_timeout_seconds) as response,
        ):
            response.raise_for_status()
            async for chunk in response.aiter_bytes(STREAM_CHUNK_BYTES):
                yield chunk

    async def delete_snapshot(self, node: QdrantNode, collection: str, snapshot_name: str) -> None:
        async with self.client(node, self.timeout_seconds) as client:
            await self.result(
                client.delete(
                    f"/collections/{collection}/snapshots/{snapshot_name}",
                    params={"wait": "true"},
                    timeout=self.timeout_seconds,
                )
            )
        logger.info(
            "snapshot deleted", node=node.url, collection=collection, snapshot=snapshot_name
        )

    async def recover_snapshot(
        self,
        node: QdrantNode,
        collection: str,
        location: str,
        priority: RestorePriority,
        checksum: str | None,
    ) -> None:
        body: JsonDict = {"location": location, "priority": priority.value}
        if checksum:
            body["checksum"] = checksum
        async with self.client(node, self.snapshot_timeout_seconds) as client:
            await self.result(
                client.put(
                    f"/collections/{collection}/snapshots/recover",
                    params={"wait": "true"},
                    json=body,
                    timeout=self.snapshot_timeout_seconds,
                )
            )
        logger.info("snapshot recovered", node=node.url, collection=collection)

    async def collection_info(self, node: QdrantNode, collection: str) -> JsonDict:
        async with self.client(node, self.timeout_seconds) as client:
            return await self.result(
                client.get(f"/collections/{collection}", timeout=self.timeout_seconds)
            )

    async def ready(self, node: QdrantNode) -> bool:
        try:
            async with self.client(node, 5.0) as client:
                response = await client.get("/readyz", timeout=5.0)
                return response.status_code == 200
        except (httpx.HTTPError, ConnectionError):
            return False

    async def collection_exists(self, node: QdrantNode, collection: str) -> bool:
        async with self.client(node, self.timeout_seconds) as client:
            result = await self.result(
                client.get(f"/collections/{collection}/exists", timeout=self.timeout_seconds)
            )
            return bool(result["exists"])

    async def create_collection(self, node: QdrantNode, collection: str, body: JsonDict) -> None:
        async with self.client(node, self.write_timeout_seconds) as client:
            await self.result(
                client.put(
                    f"/collections/{collection}", json=body, timeout=self.write_timeout_seconds
                )
            )
        logger.info("collection created", node=node.url, collection=collection)

    async def update_collection(self, node: QdrantNode, collection: str, body: JsonDict) -> None:
        async with self.client(node, self.write_timeout_seconds) as client:
            await self.result(
                client.patch(
                    f"/collections/{collection}", json=body, timeout=self.write_timeout_seconds
                )
            )
        logger.info("collection updated", node=node.url, collection=collection, body=body)

    async def delete_collection(self, node: QdrantNode, collection: str) -> None:
        async with self.client(node, self.write_timeout_seconds) as client:
            response = await client.delete(
                f"/collections/{collection}", timeout=self.write_timeout_seconds
            )
            if response.status_code != 404:
                response.raise_for_status()
        logger.info("collection deleted", node=node.url, collection=collection)

    async def list_aliases(self, node: QdrantNode) -> dict[str, str]:
        async with self.client(node, self.timeout_seconds) as client:
            result = await self.result(client.get("/aliases", timeout=self.timeout_seconds))
            return {a["alias_name"]: a["collection_name"] for a in result["aliases"]}

    async def update_aliases(self, node: QdrantNode, actions: list[JsonDict]) -> None:
        async with self.client(node, self.timeout_seconds) as client:
            await self.result(
                client.post(
                    "/collections/aliases",
                    json={"actions": actions},
                    timeout=self.timeout_seconds,
                )
            )
        logger.info("aliases updated", node=node.url, actions=actions)

    async def create_payload_index(
        self, node: QdrantNode, collection: str, field_name: str, field_schema: str | JsonDict
    ) -> None:
        async with self.client(node, self.write_timeout_seconds) as client:
            await self.result(
                client.put(
                    f"/collections/{collection}/index",
                    params={"wait": "true"},
                    json={"field_name": field_name, "field_schema": field_schema},
                    timeout=self.write_timeout_seconds,
                )
            )
        logger.info("payload index created", collection=collection, field=field_name)

    async def delete_payload_index(
        self, node: QdrantNode, collection: str, field_name: str
    ) -> None:
        async with self.client(node, self.write_timeout_seconds) as client:
            await self.result(
                client.delete(
                    f"/collections/{collection}/index/{field_name}",
                    params={"wait": "true"},
                    timeout=self.write_timeout_seconds,
                )
            )
        logger.info("payload index deleted", collection=collection, field=field_name)

    async def list_shard_keys(self, node: QdrantNode, collection: str) -> list[Any]:
        async with self.client(node, self.timeout_seconds) as client:
            result = await self.result(
                client.get(f"/collections/{collection}/shards", timeout=self.timeout_seconds)
            )
            entries: list[JsonDict] = result.get("shard_keys") or []
            return [entry["key"] for entry in entries]

    async def create_shard_key(self, node: QdrantNode, collection: str, body: JsonDict) -> None:
        async with self.client(node, self.write_timeout_seconds) as client:
            await self.result(
                client.put(
                    f"/collections/{collection}/shards",
                    json=body,
                    timeout=self.write_timeout_seconds,
                )
            )
        logger.info("shard key created", collection=collection, shard_key=body["shard_key"])

    async def count_points(self, node: QdrantNode, collection: str) -> int:
        async with self.client(node, self.timeout_seconds) as client:
            result = await self.result(
                client.post(
                    f"/collections/{collection}/points/count",
                    json={"exact": False},
                    timeout=self.timeout_seconds,
                )
            )
            return int(result["count"])

    async def scroll_points(
        self, node: QdrantNode, collection: str, offset: Any, limit: int
    ) -> tuple[list[JsonDict], Any]:
        body: JsonDict = {"limit": limit, "with_payload": True, "with_vector": True}
        if offset is not None:
            body["offset"] = offset
        async with self.client(node, self.write_timeout_seconds) as client:
            result = await self.result(
                client.post(
                    f"/collections/{collection}/points/scroll",
                    json=body,
                    timeout=self.write_timeout_seconds,
                )
            )
            return list(result["points"]), result.get("next_page_offset")

    async def upsert_points(
        self, node: QdrantNode, collection: str, points: list[JsonDict], shard_key: Any = None
    ) -> None:
        body: JsonDict = {"points": points}
        if shard_key is not None:
            body["shard_key"] = shard_key
        async with self.client(node, self.write_timeout_seconds) as client:
            await self.result(
                client.put(
                    f"/collections/{collection}/points",
                    params={"wait": "true"},
                    json=body,
                    timeout=self.write_timeout_seconds,
                )
            )

    @staticmethod
    async def result(request: Any) -> JsonDict:
        response: httpx.Response = await request
        response.raise_for_status()
        return response.json()["result"]
