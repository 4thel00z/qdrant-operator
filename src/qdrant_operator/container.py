"""Wires adapters into use cases and owns pooled adapter lifecycle."""

import os
from dataclasses import dataclass
from dataclasses import field

import httpx
from kubernetes_asyncio.client.exceptions import ApiException

from qdrant_operator.helm_adapter import QDRANT_CHART
from qdrant_operator.helm_adapter import QDRANT_CHART_REPO
from qdrant_operator.helm_adapter import HelmAdapter
from qdrant_operator.helm_adapter import HelmError
from qdrant_operator.jwt_adapter import JwtAdapter
from qdrant_operator.kubernetes_adapter import KubernetesAdapter
from qdrant_operator.kubernetes_adapter import load_kubernetes_config
from qdrant_operator.ports import HelmPort
from qdrant_operator.ports import KubernetesPort
from qdrant_operator.ports import QdrantPort
from qdrant_operator.ports import StoragePort
from qdrant_operator.ports import TokenPort
from qdrant_operator.qdrant_adapter import QdrantAdapter
from qdrant_operator.s3_adapter import S3Adapter
from qdrant_operator.usecases import ClusterNotFoundError
from qdrant_operator.usecases import ClusterNotReadyError
from qdrant_operator.usecases import DeleteBackupData
from qdrant_operator.usecases import DeleteCluster
from qdrant_operator.usecases import DeleteCollection
from qdrant_operator.usecases import ExecuteBackup
from qdrant_operator.usecases import ExecuteMigration
from qdrant_operator.usecases import ExecuteRestore
from qdrant_operator.usecases import ExpireBackup
from qdrant_operator.usecases import IssueAccessKey
from qdrant_operator.usecases import ObserveCluster
from qdrant_operator.usecases import ProcessSchedule
from qdrant_operator.usecases import ReconcileCluster
from qdrant_operator.usecases import ReconcileCollection
from qdrant_operator.usecases import SourceNotReadyError

FALSY_VALUES = frozenset({"0", "false", "no", "off"})


def env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in FALSY_VALUES


def is_transient_error(error: Exception) -> bool:
    """True for dependency-not-ready and transient I/O errors that should be retried."""
    if isinstance(
        error,
        (
            ClusterNotFoundError,
            ClusterNotReadyError,
            SourceNotReadyError,
            KeyError,
            ConnectionError,
            TimeoutError,
            httpx.TransportError,
            HelmError,
        ),
    ):
        return True
    if isinstance(error, httpx.HTTPStatusError):
        code = error.response.status_code
        return code in (408, 429) or code >= 500
    if isinstance(error, ApiException):
        status = int(error.status or 0)
        return status in (408, 429) or status >= 500
    return False


@dataclass
class Container:
    helm: HelmPort = field(default_factory=HelmAdapter)
    kubernetes: KubernetesPort = field(default_factory=KubernetesAdapter)
    storage: StoragePort = field(default_factory=S3Adapter)
    qdrant: QdrantPort = field(default_factory=QdrantAdapter)
    token: TokenPort = field(default_factory=JwtAdapter)
    allow_cross_namespace: bool = True

    @classmethod
    def from_env(cls) -> "Container":
        chart = os.environ.get("QDRANT_HELM_CHART") or QDRANT_CHART
        repo = os.environ.get("QDRANT_HELM_REPO", QDRANT_CHART_REPO)
        return cls(
            helm=HelmAdapter(chart=chart, repo=repo),
            kubernetes=KubernetesAdapter(pooled=True),
            storage=S3Adapter(pooled=True),
            qdrant=QdrantAdapter(pooled=True),
            token=JwtAdapter(),
            allow_cross_namespace=env_bool("ALLOW_CROSS_NAMESPACE_REFS", default=True),
        )

    async def startup(self) -> None:
        await load_kubernetes_config()

    async def close(self) -> None:
        for adapter in (self.kubernetes, self.qdrant, self.storage):
            closer = getattr(adapter, "close", None)
            if closer is not None:
                await closer()

    def reconcile_cluster(self) -> ReconcileCluster:
        return ReconcileCluster(helm=self.helm, kubernetes=self.kubernetes)

    def observe_cluster(self) -> ObserveCluster:
        return ObserveCluster(kubernetes=self.kubernetes)

    def delete_cluster(self) -> DeleteCluster:
        return DeleteCluster(helm=self.helm)

    def execute_backup(self) -> ExecuteBackup:
        return ExecuteBackup(
            qdrant=self.qdrant,
            storage=self.storage,
            kubernetes=self.kubernetes,
            allow_cross_namespace=self.allow_cross_namespace,
        )

    def delete_backup_data(self) -> DeleteBackupData:
        return DeleteBackupData(storage=self.storage, kubernetes=self.kubernetes)

    def expire_backup(self) -> ExpireBackup:
        return ExpireBackup(kubernetes=self.kubernetes)

    def execute_restore(self) -> ExecuteRestore:
        return ExecuteRestore(
            qdrant=self.qdrant,
            storage=self.storage,
            kubernetes=self.kubernetes,
            allow_cross_namespace=self.allow_cross_namespace,
        )

    def process_schedule(self) -> ProcessSchedule:
        return ProcessSchedule(kubernetes=self.kubernetes)

    def reconcile_collection(self) -> ReconcileCollection:
        return ReconcileCollection(
            qdrant=self.qdrant,
            kubernetes=self.kubernetes,
            allow_cross_namespace=self.allow_cross_namespace,
        )

    def delete_collection(self) -> DeleteCollection:
        return DeleteCollection(
            qdrant=self.qdrant,
            kubernetes=self.kubernetes,
            allow_cross_namespace=self.allow_cross_namespace,
        )

    def issue_access_key(self) -> IssueAccessKey:
        return IssueAccessKey(
            kubernetes=self.kubernetes,
            token=self.token,
            allow_cross_namespace=self.allow_cross_namespace,
        )

    def execute_migration(self) -> ExecuteMigration:
        return ExecuteMigration(
            qdrant=self.qdrant,
            kubernetes=self.kubernetes,
            allow_cross_namespace=self.allow_cross_namespace,
        )
