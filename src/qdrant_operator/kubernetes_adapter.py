"""Kubernetes API adapter. Client configuration is loaded once at operator startup."""

import base64
from collections.abc import AsyncGenerator
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from typing import cast

from kubernetes_asyncio import client
from kubernetes_asyncio import config as kubernetes_config
from kubernetes_asyncio.client.exceptions import ApiException
from loguru import logger

from qdrant_operator.domain import JsonDict
from qdrant_operator.domain import ResourceKind
from qdrant_operator.domain import ResourceRef
from qdrant_operator.domain import SecretRef
from qdrant_operator.domain import StatefulSetStatus

config: Any = kubernetes_config
MERGE_PATCH = "application/merge-patch+json"


async def load_kubernetes_config() -> None:
    """In-cluster service account when present, otherwise the local kubeconfig."""
    try:
        config.load_incluster_config()
        logger.info("kubernetes config loaded", source="in-cluster")
    except config.ConfigException:
        await config.load_kube_config()
        logger.info("kubernetes config loaded", source="kubeconfig")


@dataclass
class KubernetesAdapter:
    pooled: bool = False
    shared_client: Any = None

    @asynccontextmanager
    async def api(self) -> AsyncGenerator[Any]:
        if self.pooled:
            if self.shared_client is None:
                self.shared_client = client.ApiClient()
            yield self.shared_client
            return
        api_client: Any = client.ApiClient()
        async with api_client as api:
            yield api

    async def close(self) -> None:
        if self.shared_client is None:
            return
        await self.shared_client.close()
        self.shared_client = None

    async def get_secret(self, name: str, namespace: str) -> dict[str, str] | None:
        async with self.api() as api:
            try:
                secret = await client.CoreV1Api(api).read_namespaced_secret(
                    name=name, namespace=namespace
                )
            except ApiException as error:
                if error.status == 404:
                    return None
                raise
        raw: dict[str, str] = secret.data or {}
        return {key: base64.b64decode(encoded).decode() for key, encoded in raw.items() if encoded}

    async def get_secret_value(self, secret_ref: SecretRef) -> str:
        data = await self.get_secret(secret_ref.name, secret_ref.namespace)
        if data is None:
            raise KeyError(f"Secret {secret_ref.namespace}/{secret_ref.name} not found")
        value = data.get(secret_ref.key)
        if not value:
            raise KeyError(
                f"Key {secret_ref.key} not found in secret {secret_ref.namespace}/{secret_ref.name}"
            )
        return value

    async def apply_secret(
        self, name: str, namespace: str, data: Mapping[str, str], owner: JsonDict
    ) -> None:
        owner_reference = client.V1OwnerReference(
            api_version=owner["apiVersion"],
            kind=owner["kind"],
            name=owner["name"],
            uid=owner["uid"],
            controller=owner.get("controller", True),
            block_owner_deletion=owner.get("blockOwnerDeletion", True),
        )
        body = client.V1Secret(
            metadata=client.V1ObjectMeta(
                name=name, namespace=namespace, owner_references=[owner_reference]
            ),
            type="Opaque",
            string_data=dict(data),
        )
        async with self.api() as api:
            core = client.CoreV1Api(api)
            try:
                await core.create_namespaced_secret(namespace=namespace, body=body)
            except ApiException as error:
                if error.status != 409:
                    raise
                existing: Any = await core.read_namespaced_secret(name=name, namespace=namespace)
                owners: list[Any] = existing.metadata.owner_references or []
                if all(ref.uid != owner["uid"] for ref in owners):
                    raise PermissionError(
                        f"Secret {namespace}/{name} exists and is not owned by this resource"
                    ) from error
                await core.replace_namespaced_secret(name=name, namespace=namespace, body=body)
        logger.info("secret applied", name=name, namespace=namespace)

    async def get_custom_resource(self, ref: ResourceRef) -> JsonDict | None:
        async with self.api() as api:
            try:
                body = await client.CustomObjectsApi(api).get_namespaced_custom_object(
                    group=ref.kind.group,
                    version=ref.kind.version,
                    namespace=ref.namespace,
                    plural=ref.kind.plural,
                    name=ref.name,
                )
            except ApiException as error:
                if error.status == 404:
                    return None
                raise
        return cast(JsonDict, body)

    async def list_custom_resources(
        self, kind: ResourceKind, namespace: str, label_selector: str | None = None
    ) -> list[JsonDict]:
        async with self.api() as api:
            result = await client.CustomObjectsApi(api).list_namespaced_custom_object(
                group=kind.group,
                version=kind.version,
                namespace=namespace,
                plural=kind.plural,
                label_selector=label_selector or "",
            )
        return cast(list[JsonDict], cast(JsonDict, result).get("items", []))

    async def create_custom_resource(self, kind: ResourceKind, body: JsonDict) -> JsonDict:
        metadata = body["metadata"]
        async with self.api() as api:
            try:
                created = await client.CustomObjectsApi(api).create_namespaced_custom_object(
                    group=kind.group,
                    version=kind.version,
                    namespace=metadata["namespace"],
                    plural=kind.plural,
                    body=body,
                )
            except ApiException as error:
                if error.status == 409:
                    raise FileExistsError(
                        f"{kind.kind} {metadata['namespace']}/{metadata['name']} already exists"
                    ) from error
                raise
        logger.info("resource created", kind=kind.kind, name=metadata["name"])
        return cast(JsonDict, created)

    async def delete_custom_resource(self, ref: ResourceRef) -> None:
        async with self.api() as api:
            try:
                await client.CustomObjectsApi(api).delete_namespaced_custom_object(
                    group=ref.kind.group,
                    version=ref.kind.version,
                    namespace=ref.namespace,
                    plural=ref.kind.plural,
                    name=ref.name,
                )
            except ApiException as error:
                if error.status != 404:
                    raise
        logger.info("resource deleted", kind=ref.kind.kind, name=ref.name, namespace=ref.namespace)

    async def patch_status(self, ref: ResourceRef, status: JsonDict) -> None:
        async with self.api() as api:
            custom_objects: Any = client.CustomObjectsApi(api)
            await custom_objects.patch_namespaced_custom_object_status(
                group=ref.kind.group,
                version=ref.kind.version,
                namespace=ref.namespace,
                plural=ref.kind.plural,
                name=ref.name,
                body={"status": status},
                _content_type=MERGE_PATCH,
            )

    async def get_statefulset_status(self, name: str, namespace: str) -> StatefulSetStatus | None:
        async with self.api() as api:
            try:
                statefulset: Any = await client.AppsV1Api(api).read_namespaced_stateful_set_status(
                    name=name, namespace=namespace
                )
            except ApiException as error:
                if error.status == 404:
                    return None
                raise
        status = statefulset.status
        return StatefulSetStatus(
            replicas=status.replicas or 0, ready_replicas=status.ready_replicas or 0
        )
