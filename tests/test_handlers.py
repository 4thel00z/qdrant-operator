"""Unit tests for kopf handlers wired with in-memory fakes (no mock.patch)."""

from collections.abc import Iterator
from dataclasses import dataclass
from dataclasses import field
from typing import Any

import httpx
import kopf
import pytest
from kubernetes_asyncio.client.exceptions import ApiException

import qdrant_operator.handlers as handlers
from qdrant_operator.container import Container
from qdrant_operator.container import is_transient_error
from qdrant_operator.domain import ClusterPhase
from qdrant_operator.domain import CollectionPhase
from qdrant_operator.domain import JsonDict
from qdrant_operator.helm_adapter import HelmError
from qdrant_operator.jwt_adapter import JwtAdapter
from tests.fakes import FakeHelm
from tests.fakes import FakeKubernetes
from tests.fakes import FakeQdrant
from tests.fakes import FakeStorage

NS = "tenant-a"


@dataclass
class FakePatch:
    status: JsonDict = field(default_factory=dict[str, Any])


@dataclass
class FakeLogger:
    messages: list[str] = field(default_factory=list[str])

    def info(self, message: str) -> None:
        self.messages.append(message)

    def warning(self, message: str) -> None:
        self.messages.append(message)


@pytest.fixture
def fake_container() -> Iterator[tuple[Container, FakeHelm, FakeKubernetes, FakeQdrant]]:
    helm = FakeHelm()
    kubernetes = FakeKubernetes()
    qdrant = FakeQdrant()
    storage = FakeStorage()
    container = Container(
        helm=helm, kubernetes=kubernetes, storage=storage, qdrant=qdrant, token=JwtAdapter()
    )
    handlers.set_container(container)
    try:
        yield container, helm, kubernetes, qdrant
    finally:
        handlers.set_container(None)


def test_is_transient_error_classifies_http_and_k8s_status_codes() -> None:
    req = httpx.Request("GET", "http://qdrant")
    assert is_transient_error(ConnectionError("refused"))
    assert is_transient_error(HelmError("timeout"))
    assert is_transient_error(
        httpx.HTTPStatusError("busy", request=req, response=httpx.Response(503, request=req))
    )
    assert not is_transient_error(
        httpx.HTTPStatusError("bad", request=req, response=httpx.Response(400, request=req))
    )
    assert is_transient_error(ApiException(status=429, reason="TooManyRequests"))
    assert is_transient_error(ApiException(status=502, reason="BadGateway"))
    assert not is_transient_error(ApiException(status=404, reason="NotFound"))
    assert not is_transient_error(ValueError("bad spec"))


async def test_reconcile_cluster_skips_resume_and_records_failed_on_helm_error(
    fake_container: tuple[Container, FakeHelm, FakeKubernetes, FakeQdrant],
) -> None:
    _, helm, _, _ = fake_container
    meta: JsonDict = {"name": "db", "namespace": NS, "uid": "u1", "generation": 1}
    spec: JsonDict = {"version": "1.16.3", "replicas": 1}
    body: JsonDict = {
        "apiVersion": "qdrant.io/v1alpha1",
        "kind": "QdrantCluster",
        "metadata": meta,
        "spec": spec,
    }
    patch: Any = FakePatch()
    log = FakeLogger()

    await handlers.reconcile_cluster(
        spec=spec,
        meta=meta,
        status={},
        body=body,
        patch=patch,
        reason=kopf.Reason.CREATE,
        logger=log,
    )
    assert helm.apply_calls == 1
    assert patch.status["phase"] == ClusterPhase.PENDING.value

    resume_patch: Any = FakePatch()
    await handlers.reconcile_cluster(
        spec=spec,
        meta=meta,
        status=patch.status,
        body=body,
        patch=resume_patch,
        reason=kopf.Reason.RESUME,
        logger=log,
    )
    assert helm.apply_calls == 1
    assert resume_patch.status == {}

    helm.apply_error = HelmError("repo unreachable")
    fail_patch: Any = FakePatch()
    with pytest.raises(kopf.TemporaryError):
        await handlers.reconcile_cluster(
            spec=spec,
            meta={**meta, "generation": 2},
            status=patch.status,
            body=body,
            patch=fail_patch,
            reason=kopf.Reason.UPDATE,
            logger=log,
        )
    assert fail_patch.status["phase"] == ClusterPhase.FAILED.value


async def test_delete_cluster_marks_terminating_and_uninstalls(
    fake_container: tuple[Container, FakeHelm, FakeKubernetes, FakeQdrant],
) -> None:
    _, helm, _, _ = fake_container
    await helm.apply("qdrant-db", NS, "1.16.3", {})
    patch: Any = FakePatch()

    await handlers.delete_cluster(
        spec={"version": "1.16.3"},
        meta={"name": "db", "namespace": NS},
        status={"phase": "Running"},
        patch=patch,
        logger=FakeLogger(),
    )

    assert patch.status["phase"] == ClusterPhase.TERMINATING.value
    assert helm.releases == {}


async def test_reconcile_collection_sets_pending_condition_and_retries_transient_errors(
    fake_container: tuple[Container, FakeHelm, FakeKubernetes, FakeQdrant],
) -> None:
    _, _, kubernetes, qdrant = fake_container
    qdrant.is_ready = False
    kubernetes.put_resource(
        {
            "apiVersion": "qdrant.io/v1alpha1",
            "kind": "QdrantCluster",
            "metadata": {"name": "db", "namespace": NS},
            "spec": {"version": "1.16.3"},
        }
    )
    patch: Any = FakePatch()

    with pytest.raises(kopf.TemporaryError):
        await handlers.reconcile_collection(
            spec={"clusterRef": {"name": "db"}, "vectors": [{"size": 4, "distance": "Cosine"}]},
            meta={"name": "docs", "namespace": NS, "generation": 1},
            status={},
            patch=patch,
            logger=FakeLogger(),
        )

    assert patch.status["phase"] == CollectionPhase.PENDING.value
    assert patch.status["conditions"][0]["reason"] == "WaitingForDependency"


@pytest.mark.usefixtures("fake_container")
async def test_execute_migration_preserves_progress_on_permanent_error() -> None:
    patch: Any = FakePatch()
    existing_status: JsonDict = {
        "phase": "Running",
        "source": "tenant-a/old",
        "collections": [
            {
                "name": "docs",
                "targetName": "docs",
                "status": "Running",
                "pointsTotal": 100,
                "pointsCopied": 40,
                "offset": 41,
            }
        ],
    }

    with pytest.raises(kopf.PermanentError):
        await handlers.execute_migration(
            spec={"source": {}, "targetClusterRef": {"name": "target"}},
            meta={"name": "move", "namespace": NS},
            status=existing_status,
            patch=patch,
            logger=FakeLogger(),
        )

    assert patch.status["phase"] == "Failed"
    assert patch.status["source"] == "tenant-a/old"
    assert patch.status["collections"][0]["offset"] == 41


@pytest.mark.usefixtures("fake_container")
async def test_process_schedule_records_invalid_cron_condition() -> None:
    patch: Any = FakePatch()
    log = FakeLogger()

    await handlers.process_schedule(
        spec={
            "schedule": "99 99 * * *",
            "clusterRef": {"name": "db"},
            "storage": {"s3": {"bucket": "b", "credentialsSecretRef": {"name": "c"}}},
        },
        meta={"name": "bad-sched", "namespace": NS},
        status={},
        body={"metadata": {"name": "bad-sched", "namespace": NS, "uid": "u1"}},
        patch=patch,
        logger=log,
    )

    assert patch.status["conditions"][0]["reason"] == "InvalidSpec"
