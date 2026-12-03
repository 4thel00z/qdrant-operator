"""Application use cases: orchestrate ports, never touch I/O libraries directly."""

import asyncio
import json
import secrets
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import replace
from datetime import UTC
from datetime import datetime
from functools import partial
from typing import Any

from loguru import logger

from qdrant_operator.domain import BACKUPS
from qdrant_operator.domain import MANIFEST_KEY
from qdrant_operator.domain import TOKEN_SECRET_KEY
from qdrant_operator.domain import URL_SECRET_KEY
from qdrant_operator.domain import AccessKeyPhase
from qdrant_operator.domain import AccessKeySpec
from qdrant_operator.domain import AccessKeyStatus
from qdrant_operator.domain import BackupManifest
from qdrant_operator.domain import BackupPhase
from qdrant_operator.domain import BackupRecord
from qdrant_operator.domain import BackupScheduleSpec
from qdrant_operator.domain import BackupScheduleStatus
from qdrant_operator.domain import BackupSpec
from qdrant_operator.domain import BackupStatus
from qdrant_operator.domain import ClusterConnection
from qdrant_operator.domain import ClusterPhase
from qdrant_operator.domain import ClusterRef
from qdrant_operator.domain import ClusterSpec
from qdrant_operator.domain import ClusterStatus
from qdrant_operator.domain import CollectionBackup
from qdrant_operator.domain import CollectionBackupStatus
from qdrant_operator.domain import CollectionMigration
from qdrant_operator.domain import CollectionPhase
from qdrant_operator.domain import CollectionSpec
from qdrant_operator.domain import CollectionStatus
from qdrant_operator.domain import ConcurrencyPolicy
from qdrant_operator.domain import Condition
from qdrant_operator.domain import ConditionStatus
from qdrant_operator.domain import CredentialsSecretRef
from qdrant_operator.domain import DeletionPolicy
from qdrant_operator.domain import JsonDict
from qdrant_operator.domain import MigrationPhase
from qdrant_operator.domain import MigrationSpec
from qdrant_operator.domain import MigrationStatus
from qdrant_operator.domain import QdrantNode
from qdrant_operator.domain import ResourceRef
from qdrant_operator.domain import RestoredCollection
from qdrant_operator.domain import RestorePhase
from qdrant_operator.domain import RestoreProgress
from qdrant_operator.domain import RestoreSpec
from qdrant_operator.domain import RestoreStatus
from qdrant_operator.domain import S3Credentials
from qdrant_operator.domain import S3StorageSpec
from qdrant_operator.domain import SchedulePhase
from qdrant_operator.domain import SnapshotRecord
from qdrant_operator.domain import chart_version
from qdrant_operator.domain import create_body_from_config
from qdrant_operator.domain import format_size
from qdrant_operator.domain import group_by_shard_key
from qdrant_operator.domain import is_subset
from qdrant_operator.domain import join_key
from qdrant_operator.domain import key_fingerprint
from qdrant_operator.domain import owner_reference
from qdrant_operator.domain import parse_time
from qdrant_operator.domain import payload_indexes_from_schema
from qdrant_operator.domain import set_condition
from qdrant_operator.domain import sparse_vector_names
from qdrant_operator.domain import to_point_struct
from qdrant_operator.domain import vector_layout
from qdrant_operator.ports import HelmPort
from qdrant_operator.ports import KubernetesPort
from qdrant_operator.ports import QdrantPort
from qdrant_operator.ports import StoragePort
from qdrant_operator.ports import TokenPort

RECENT_BACKUPS_LIMIT = 10
PROGRESS_EVERY_BATCHES = 20
PRESIGNED_URL_TTL_SECONDS = 3600
GENERATED_KEY_BYTES = 32


class ClusterNotFoundError(LookupError):
    """The referenced QdrantCluster does not exist; callers retry rather than fail."""


class SourceNotReadyError(RuntimeError):
    """The referenced QdrantBackup has not completed yet; callers retry rather than fail."""


class ClusterNotReadyError(RuntimeError):
    """The QdrantCluster does not answer /readyz yet; callers retry rather than fail."""


def now_utc() -> datetime:
    return datetime.now(UTC)


def check_namespace_allowed(
    caller_namespace: str | None, target_namespace: str, allow_cross_namespace: bool
) -> None:
    if allow_cross_namespace or not caller_namespace or caller_namespace == target_namespace:
        return
    raise PermissionError(
        f"Cross-namespace reference from {caller_namespace} to {target_namespace} is not allowed"
    )


async def read_credentials(kubernetes: KubernetesPort, ref: CredentialsSecretRef) -> S3Credentials:
    data = await kubernetes.get_secret(ref.name, ref.namespace)
    if data is None:
        raise KeyError(f"Secret {ref.namespace}/{ref.name} not found")
    access_key = data.get(ref.access_key_id_key)
    if not access_key:
        raise KeyError(
            f"Key {ref.access_key_id_key} not found in secret {ref.namespace}/{ref.name}"
        )
    secret_key = data.get(ref.secret_access_key_key)
    if not secret_key:
        raise KeyError(
            f"Key {ref.secret_access_key_key} not found in secret {ref.namespace}/{ref.name}"
        )
    return S3Credentials(access_key_id=access_key, secret_access_key=secret_key)


@dataclass
class ResolveCluster:
    kubernetes: KubernetesPort
    allow_cross_namespace: bool = True

    async def load_cluster(
        self, ref: ClusterRef, caller_namespace: str | None = None
    ) -> ClusterSpec:
        check_namespace_allowed(caller_namespace, ref.namespace, self.allow_cross_namespace)
        body = await self.kubernetes.get_custom_resource(ref.to_resource_ref())
        if not body:
            raise ClusterNotFoundError(f"QdrantCluster {ref.namespace}/{ref.name} not found")
        return ClusterSpec.from_dict(body["spec"], body["metadata"])

    async def execute(
        self, ref: ClusterRef, caller_namespace: str | None = None
    ) -> ClusterConnection:
        spec = await self.load_cluster(ref, caller_namespace)
        api_key = await self.read_api_key(spec)
        ca_cert = await self.read_ca_cert(spec)
        return ClusterConnection(
            service=QdrantNode(spec.service_url(), api_key, ca_cert),
            nodes=tuple(QdrantNode(url, api_key, ca_cert) for url in spec.node_urls()),
        )

    async def read_api_key(self, spec: ClusterSpec) -> str | None:
        candidates = spec.api_key_secret_refs()
        if not candidates:
            return None
        first_error: KeyError | None = None
        for secret_ref in candidates:
            try:
                return await self.kubernetes.get_secret_value(secret_ref)
            except KeyError as error:
                if first_error is None:
                    first_error = error
        assert first_error is not None
        raise first_error

    async def read_ca_cert(self, spec: ClusterSpec) -> str | None:
        secret_ref = spec.tls.ca_secret_ref(spec.namespace)
        if not secret_ref:
            return None
        try:
            return await self.kubernetes.get_secret_value(secret_ref)
        except KeyError:
            return None


@dataclass
class ReconcileCluster:
    helm: HelmPort
    kubernetes: KubernetesPort

    async def execute(
        self,
        spec: ClusterSpec,
        generation: int | None,
        current: ClusterStatus,
        owner: Mapping[str, Any] | None = None,
        resume: bool = False,
    ) -> ClusterStatus:
        exists = await self.helm.release_exists(spec.release_name, spec.namespace)
        if (
            resume
            and exists
            and current.observed_generation is not None
            and current.observed_generation == generation
        ):
            return current
        if spec.generated_keys():
            await self.ensure_generated_keys(spec, owner)
        await self.helm.apply(
            release_name=spec.release_name,
            namespace=spec.namespace,
            chart_version=chart_version(spec.version),
            values=spec.to_helm_values(),
        )
        phase = ClusterPhase.UPGRADING if exists else ClusterPhase.PENDING
        conditions = set_condition(
            current.conditions,
            Condition(
                type="Progressing",
                status=ConditionStatus.TRUE,
                last_transition_time=now_utc(),
                reason="HelmReleaseApplied",
                message=f"Helm release {spec.release_name} applied",
            ),
        )
        return replace(
            current,
            phase=phase,
            replicas=spec.replicas,
            helm_release=spec.release_name,
            endpoint=spec.service_url(),
            version=spec.version,
            conditions=tuple(conditions),
            observed_generation=generation,
        )

    async def ensure_generated_keys(
        self, spec: ClusterSpec, owner: Mapping[str, Any] | None
    ) -> None:
        """Ensure the operator-owned Secret holds every auto-generated API key.

        Migrates keys from the legacy chart-generated Secret when upgrading an existing cluster
        so an operator upgrade never silently rotates a live cluster's API key.
        """
        wanted = spec.generated_keys()
        existing = await self.kubernetes.get_secret(spec.generated_keys_secret, spec.namespace)
        current_data = dict(existing or {})
        missing = [key for key in wanted if not current_data.get(key)]
        if not missing:
            return
        if owner is None:
            raise ValueError(
                f"Owner metadata required to create secret {spec.generated_keys_secret}"
            )
        legacy = await self.kubernetes.get_secret(spec.chart_keys_secret, spec.namespace) or {}
        for key in missing:
            current_data[key] = legacy.get(key) or secrets.token_hex(GENERATED_KEY_BYTES)
        await self.kubernetes.apply_secret(
            spec.generated_keys_secret,
            spec.namespace,
            current_data,
            owner_reference(owner),
        )


@dataclass
class ObserveCluster:
    """Lift StatefulSet readiness into the QdrantCluster status."""

    kubernetes: KubernetesPort

    async def execute(self, spec: ClusterSpec, current: ClusterStatus) -> ClusterStatus:
        statefulset = await self.kubernetes.get_statefulset_status(
            spec.release_name, spec.namespace
        )
        ready_replicas = statefulset.ready_replicas if statefulset else 0
        ready = ready_replicas >= spec.replicas
        phase = ClusterPhase.RUNNING if ready else self.pending_phase(current)
        conditions = set_condition(
            current.conditions,
            Condition(
                type="Ready",
                status=ConditionStatus.TRUE if ready else ConditionStatus.FALSE,
                last_transition_time=now_utc(),
                reason="AllReplicasReady" if ready else "ReplicasNotReady",
                message=f"{ready_replicas}/{spec.replicas} replicas ready",
            ),
        )
        if ready:
            conditions = set_condition(
                conditions,
                Condition(
                    type="Progressing",
                    status=ConditionStatus.FALSE,
                    last_transition_time=now_utc(),
                    reason="RolloutComplete",
                    message="StatefulSet rollout complete",
                ),
            )
        return replace(
            current,
            phase=phase,
            replicas=spec.replicas,
            ready_replicas=ready_replicas,
            endpoint=spec.service_url(),
            conditions=tuple(conditions),
        )

    @staticmethod
    def pending_phase(current: ClusterStatus) -> ClusterPhase:
        if current.phase in (ClusterPhase.UPGRADING, ClusterPhase.FAILED, ClusterPhase.TERMINATING):
            return current.phase
        return ClusterPhase.PENDING


@dataclass
class DeleteCluster:
    helm: HelmPort

    async def execute(self, spec: ClusterSpec) -> None:
        if not await self.helm.release_exists(spec.release_name, spec.namespace):
            return
        await self.helm.uninstall(spec.release_name, spec.namespace)


@dataclass
class ExecuteBackup:
    qdrant: QdrantPort
    storage: StoragePort
    kubernetes: KubernetesPort
    allow_cross_namespace: bool = True

    async def execute(self, spec: BackupSpec, ref: ResourceRef) -> BackupStatus:
        start_time = now_utc()
        connection = await ResolveCluster(self.kubernetes, self.allow_cross_namespace).execute(
            spec.cluster_ref, spec.namespace
        )
        credentials = await read_credentials(self.kubernetes, spec.storage.credentials_secret_ref)
        await self.kubernetes.patch_status(
            ref, BackupStatus(phase=BackupPhase.IN_PROGRESS, start_time=start_time).to_dict()
        )

        collections = spec.collections or tuple(
            await self.qdrant.list_collections(connection.service)
        )
        statuses = [
            await self.backup_collection(spec, credentials, connection, collection)
            for collection in collections
        ]
        completed = [s for s in statuses if s.status == BackupPhase.COMPLETED]
        failed = [s for s in statuses if s.status == BackupPhase.FAILED]

        manifest = BackupManifest(
            backup_name=spec.name,
            cluster=spec.cluster_ref,
            node_count=len(connection.nodes),
            created_at=start_time,
            collections=tuple(CollectionBackup(s.name, s.snapshots) for s in completed),
        )
        await self.storage.put_object(
            spec.storage,
            credentials,
            join_key(spec.root_key, MANIFEST_KEY),
            json.dumps(manifest.to_dict()).encode(),
        )

        completion_time = now_utc()
        phase = BackupPhase.FAILED if failed else BackupPhase.COMPLETED
        return BackupStatus(
            phase=phase,
            start_time=start_time,
            completion_time=completion_time,
            expires_at=spec.expires_at(completion_time),
            s3_path=spec.storage.uri(spec.name),
            total_size=format_size(manifest.size_bytes),
            collections=tuple(statuses),
            error=failed[0].error if failed else None,
            conditions=(
                Condition(
                    type="Complete",
                    status=ConditionStatus.FALSE if failed else ConditionStatus.TRUE,
                    last_transition_time=completion_time,
                    reason="BackupFailed" if failed else "BackupCompleted",
                    message=f"Backed up {len(completed)}/{len(collections)} collections",
                ),
            ),
        )

    async def backup_collection(
        self,
        spec: BackupSpec,
        credentials: S3Credentials,
        connection: ClusterConnection,
        collection: str,
    ) -> CollectionBackupStatus:
        try:
            records = [
                await self.backup_node(spec, credentials, node, index, collection)
                for index, node in enumerate(connection.nodes)
            ]
        except Exception as error:
            return CollectionBackupStatus(
                name=collection, status=BackupPhase.FAILED, error=str(error)
            )
        return CollectionBackupStatus(
            name=collection, status=BackupPhase.COMPLETED, snapshots=tuple(records)
        )

    async def backup_node(
        self,
        spec: BackupSpec,
        credentials: S3Credentials,
        node: QdrantNode,
        index: int,
        collection: str,
    ) -> SnapshotRecord:
        """Snapshot one node's shards of a collection and stream them straight into the bucket."""
        snapshot = await self.qdrant.create_snapshot(node, collection)
        key = spec.snapshot_key(collection, index, snapshot.name)
        upload_failed = False
        try:
            size = await self.storage.upload_stream(
                spec.storage,
                credentials,
                key,
                self.qdrant.stream_snapshot(node, collection, snapshot.name),
            )
        except Exception:
            upload_failed = True
            raise
        finally:
            try:
                await self.qdrant.delete_snapshot(node, collection, snapshot.name)
            except Exception as cleanup_error:
                if not upload_failed:
                    raise
                logger.warning(
                    "failed to delete temporary snapshot after upload error",
                    node=node.url,
                    collection=collection,
                    snapshot=snapshot.name,
                    error=str(cleanup_error),
                )
        return SnapshotRecord(
            node_index=index,
            key=key,
            snapshot_name=snapshot.name,
            size_bytes=size,
            checksum=snapshot.checksum,
        )


@dataclass
class DeleteBackupData:
    storage: StoragePort
    kubernetes: KubernetesPort

    async def execute(self, spec: BackupSpec) -> int:
        credentials = await read_credentials(self.kubernetes, spec.storage.credentials_secret_ref)
        return await self.storage.delete_prefix(spec.storage, credentials, spec.root_key)


@dataclass
class ExpireBackup:
    """Delete a QdrantBackup once its retentionDays have passed."""

    kubernetes: KubernetesPort

    async def execute(self, ref: ResourceRef, status: BackupStatus, now: datetime) -> bool:
        if not status.expires_at or status.expires_at > now:
            return False
        await self.kubernetes.delete_custom_resource(ref)
        return True


@dataclass(frozen=True)
class RestoreSource:
    storage: S3StorageSpec
    root_key: str
    description: str


@dataclass
class ExecuteRestore:
    qdrant: QdrantPort
    storage: StoragePort
    kubernetes: KubernetesPort
    indexing_poll_seconds: float = 5.0
    indexing_timeout_seconds: float = 3600.0
    allow_cross_namespace: bool = True

    async def execute(self, spec: RestoreSpec, ref: ResourceRef) -> RestoreStatus:
        start_time = now_utc()
        source = await self.resolve_source(spec)
        credentials = await read_credentials(self.kubernetes, source.storage.credentials_secret_ref)
        connection = await ResolveCluster(self.kubernetes, self.allow_cross_namespace).execute(
            spec.target_cluster_ref, spec.namespace
        )

        await self.kubernetes.patch_status(
            ref,
            RestoreStatus(
                phase=RestorePhase.DOWNLOADING,
                start_time=start_time,
                source_backup=source.description,
            ).to_dict(),
        )
        manifest = BackupManifest.from_dict(
            json.loads(
                await self.storage.get_object(
                    source.storage, credentials, join_key(source.root_key, MANIFEST_KEY)
                )
            )
        )
        if manifest.node_count != len(connection.nodes):
            raise ValueError(
                f"Backup was taken from {manifest.node_count} nodes but target cluster has "
                f"{len(connection.nodes)}; node counts must match"
            )
        collections = spec.select_collections(manifest.collection_names)

        restored: list[RestoredCollection] = []
        for index, collection in enumerate(collections):
            progress = RestoreProgress(len(collections), index, collection)
            await self.kubernetes.patch_status(
                ref,
                RestoreStatus(
                    phase=RestorePhase.RESTORING,
                    start_time=start_time,
                    source_backup=source.description,
                    restored_collections=tuple(restored),
                    progress=progress,
                ).to_dict(),
            )
            on_indexing = partial(
                self.kubernetes.patch_status,
                ref,
                RestoreStatus(
                    phase=RestorePhase.INDEXING,
                    start_time=start_time,
                    source_backup=source.description,
                    restored_collections=tuple(restored),
                    progress=progress,
                ).to_dict(),
            )
            restored.append(
                await self.restore_collection(
                    spec, source, credentials, connection, manifest, collection, on_indexing
                )
            )

        failed = [r for r in restored if r.status == RestorePhase.FAILED]
        completion_time = now_utc()
        return RestoreStatus(
            phase=RestorePhase.FAILED if failed else RestorePhase.COMPLETED,
            start_time=start_time,
            completion_time=completion_time,
            source_backup=source.description,
            restored_collections=tuple(restored),
            progress=RestoreProgress(len(collections), len(collections) - len(failed)),
            error=failed[0].error if failed else None,
            conditions=(
                Condition(
                    type="Complete",
                    status=ConditionStatus.FALSE if failed else ConditionStatus.TRUE,
                    last_transition_time=completion_time,
                    reason="RestoreFailed" if failed else "RestoreCompleted",
                    message=f"Restored {len(restored) - len(failed)}/{len(collections)}",
                ),
            ),
        )

    async def resolve_source(self, spec: RestoreSpec) -> RestoreSource:
        if spec.source_s3:
            return RestoreSource(
                storage=spec.source_s3,
                root_key=spec.source_s3.prefix,
                description=spec.source_s3.uri(),
            )
        if not spec.backup_ref:
            raise ValueError("QdrantRestore needs either spec.backupRef or spec.source.s3")
        check_namespace_allowed(
            spec.namespace, spec.backup_ref.namespace, self.allow_cross_namespace
        )
        body = await self.kubernetes.get_custom_resource(spec.backup_ref.to_resource_ref())
        if not body:
            raise LookupError(
                f"QdrantBackup {spec.backup_ref.namespace}/{spec.backup_ref.name} not found"
            )
        status = BackupStatus.from_dict(body.get("status", {}))
        if status.phase == BackupPhase.FAILED:
            raise ValueError(
                f"QdrantBackup {spec.backup_ref.name} failed: {status.error or 'unknown error'}"
            )
        if status.phase != BackupPhase.COMPLETED:
            raise SourceNotReadyError(
                f"QdrantBackup {spec.backup_ref.name} is {status.phase.value}, not Completed"
            )
        backup = BackupSpec.from_dict(body["spec"], body["metadata"])
        return RestoreSource(
            storage=backup.storage, root_key=backup.root_key, description=spec.backup_ref.name
        )

    async def restore_collection(
        self,
        spec: RestoreSpec,
        source: RestoreSource,
        credentials: S3Credentials,
        connection: ClusterConnection,
        manifest: BackupManifest,
        collection: str,
        on_indexing: Callable[[], Awaitable[None]],
    ) -> RestoredCollection:
        target = spec.target_name(collection)
        original = collection if collection != target else None
        backup = manifest.collection(collection)
        if not backup:
            return RestoredCollection(
                name=target,
                original_name=original,
                status=RestorePhase.FAILED,
                error=f"Collection {collection} missing from manifest",
            )
        try:
            for record in backup.snapshots:
                await self.recover_node(spec, source, credentials, connection, target, record)
            if spec.wait_for_indexing:
                await on_indexing()
            points = await self.await_indexing(spec, connection.service, target)
        except Exception as error:
            return RestoredCollection(
                name=target, original_name=original, status=RestorePhase.FAILED, error=str(error)
            )
        return RestoredCollection(
            name=target,
            original_name=original,
            status=RestorePhase.COMPLETED,
            size=format_size(backup.size_bytes),
            points_count=points,
        )

    async def recover_node(
        self,
        spec: RestoreSpec,
        source: RestoreSource,
        credentials: S3Credentials,
        connection: ClusterConnection,
        target: str,
        record: SnapshotRecord,
    ) -> None:
        """Hand the node a presigned URL so the snapshot flows bucket → node without touching us."""
        location = await self.storage.presigned_get_url(
            source.storage, credentials, record.key, PRESIGNED_URL_TTL_SECONDS
        )
        await self.qdrant.recover_snapshot(
            connection.nodes[record.node_index], target, location, spec.priority, record.checksum
        )

    async def await_indexing(
        self, spec: RestoreSpec, node: QdrantNode, collection: str
    ) -> int | None:
        deadline = asyncio.get_running_loop().time() + self.indexing_timeout_seconds
        while True:
            info = await self.qdrant.collection_info(node, collection)
            collection_status = info.get("status")
            if not spec.wait_for_indexing or collection_status == "green":
                return info.get("points_count")
            if collection_status == "red":
                raise RuntimeError(f"Collection {collection} entered red status during indexing")
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError(f"Collection {collection} did not turn green in time")
            await asyncio.sleep(self.indexing_poll_seconds)


@dataclass
class ProcessSchedule:
    kubernetes: KubernetesPort

    async def execute(
        self,
        spec: BackupScheduleSpec,
        status: BackupScheduleStatus,
        owner: Mapping[str, Any],
        now: datetime,
    ) -> BackupScheduleStatus:
        records = await self.list_backups(spec)
        await self.apply_retention(spec, records)
        active = [r for r in records if not r.finished]
        finished = [r for r in records if r.finished]

        if spec.suspend:
            return self.status_for(SchedulePhase.SUSPENDED, status, records, active, None)

        baseline = status.last_schedule_time or parse_time(
            owner["metadata"].get("creationTimestamp")
        )
        slot = spec.due(now, baseline)
        launched = await self.launch(spec, owner, slot, records, active) if slot else None
        last_schedule_time = slot if launched else status.last_schedule_time
        next_time = spec.next_slot(now)
        result = self.status_for(SchedulePhase.ACTIVE, status, records, active, next_time)
        if not launched:
            return replace(result, last_schedule_time=last_schedule_time)
        return replace(
            result,
            last_schedule_time=last_schedule_time,
            active_backup=launched,
            last_backup_name=launched if not finished else result.last_backup_name,
        )

    async def list_backups(self, spec: BackupScheduleSpec) -> list[BackupRecord]:
        bodies = await self.kubernetes.list_custom_resources(
            BACKUPS, spec.namespace, spec.label_selector
        )
        return sorted(
            (BackupRecord.from_resource(b) for b in bodies),
            key=lambda r: r.creation_time,
            reverse=True,
        )

    async def apply_retention(self, spec: BackupScheduleSpec, records: list[BackupRecord]) -> None:
        for expired in spec.retention_policy.expired(r for r in records if r.finished):
            await self.kubernetes.delete_custom_resource(
                ResourceRef(BACKUPS, expired.name, spec.namespace)
            )
            records.remove(expired)

    async def launch(
        self,
        spec: BackupScheduleSpec,
        owner: Mapping[str, Any],
        slot: datetime,
        records: list[BackupRecord],
        active: list[BackupRecord],
    ) -> str | None:
        name = spec.backup_name(slot)
        already_created = any(record.name == name for record in records)
        other_active = [record for record in active if record.name != name]
        if other_active and spec.concurrency_policy == ConcurrencyPolicy.FORBID:
            return name if already_created else None
        if other_active and spec.concurrency_policy == ConcurrencyPolicy.REPLACE:
            for record in other_active:
                await self.kubernetes.delete_custom_resource(
                    ResourceRef(BACKUPS, record.name, spec.namespace)
                )
                active.remove(record)
                if record in records:
                    records.remove(record)
        if already_created:
            return name
        try:
            await self.kubernetes.create_custom_resource(
                BACKUPS, spec.to_backup_resource(name, owner)
            )
        except FileExistsError:
            return name
        return name

    @staticmethod
    def status_for(
        phase: SchedulePhase,
        status: BackupScheduleStatus,
        records: list[BackupRecord],
        active: list[BackupRecord],
        next_time: datetime | None,
    ) -> BackupScheduleStatus:
        latest = next((r for r in records if r.finished), None)
        return BackupScheduleStatus(
            phase=phase,
            last_schedule_time=status.last_schedule_time,
            last_backup_time=latest.completion_time if latest else None,
            last_backup_name=latest.name if latest else None,
            last_backup_status=latest.phase.value if latest else None,
            next_backup_time=next_time,
            active_backup=active[0].name if active else None,
            recent_backups=tuple(records[:RECENT_BACKUPS_LIMIT]),
        )


@dataclass
class ReconcileCollection:
    """Make the Qdrant collection, its payload indexes and aliases match the spec.

    Runs on every spec change and on a timer, so a hand-deleted collection or index comes
    back. Only fields the spec declares are compared; the rest stays Qdrant's default.
    """

    qdrant: QdrantPort
    kubernetes: KubernetesPort
    allow_cross_namespace: bool = True

    async def execute(
        self, spec: CollectionSpec, generation: int | None, current: CollectionStatus
    ) -> CollectionStatus:
        connection = await ResolveCluster(self.kubernetes, self.allow_cross_namespace).execute(
            spec.cluster_ref, spec.namespace
        )
        node = connection.service
        if not await self.qdrant.ready(node):
            raise ClusterNotReadyError(f"QdrantCluster {spec.cluster_ref.name} is not ready")

        name = spec.collection_name
        if not await self.qdrant.collection_exists(node, name):
            await self.qdrant.create_collection(node, name, spec.create_body())
        info = await self.qdrant.collection_info(node, name)
        config = info.get("config", {})

        if not spec.immutable_matches(config):
            return self.status_for(
                spec,
                generation,
                current,
                info,
                CollectionPhase.DEGRADED,
                reason="ImmutableFieldMismatch",
                message="vectors, shardNumber or shardingMethod differ from the live collection; "
                "only re-creating the collection can change them",
            )
        update = spec.update_body(config)
        if update:
            await self.qdrant.update_collection(node, name, update)

        shard_keys = await self.reconcile_shard_keys(node, spec)
        indexes = await self.reconcile_indexes(
            node, spec, info.get("payload_schema", {}), current.payload_indexes
        )
        aliases = await self.reconcile_aliases(node, spec, current.aliases)
        return replace(
            self.status_for(
                spec,
                generation,
                current,
                info,
                CollectionPhase.READY,
                reason="CollectionReady",
                message=f"Collection {name} matches the spec",
            ),
            payload_indexes=indexes,
            aliases=aliases,
            shard_keys=shard_keys,
        )

    async def reconcile_shard_keys(
        self, node: QdrantNode, spec: CollectionSpec
    ) -> tuple[str | int, ...]:
        """Create declared shard keys; never drop one, since that deletes its points."""
        if spec.sharding_method != "custom":
            return ()
        existing = await self.qdrant.list_shard_keys(node, spec.collection_name)
        for shard_key in spec.shard_keys:
            if shard_key.key in existing:
                continue
            await self.qdrant.create_shard_key(node, spec.collection_name, shard_key.to_body())
            existing.append(shard_key.key)
        return tuple(existing)

    async def reconcile_indexes(
        self,
        node: QdrantNode,
        spec: CollectionSpec,
        payload_schema: Mapping[str, Any],
        managed: tuple[str, ...],
    ) -> tuple[str, ...]:
        """Create or replace declared indexes; drop only indexes this resource created earlier."""
        desired = {index.field_name: index for index in spec.payload_indexes}
        for field_name, index in desired.items():
            actual = payload_schema.get(field_name)
            if actual and index.satisfied_by(actual):
                continue
            if actual:
                await self.qdrant.delete_payload_index(node, spec.collection_name, field_name)
            await self.qdrant.create_payload_index(
                node, spec.collection_name, field_name, index.field_schema()
            )
        for field_name in managed:
            if field_name in desired or field_name not in payload_schema:
                continue
            await self.qdrant.delete_payload_index(node, spec.collection_name, field_name)
        return tuple(sorted(desired))

    async def reconcile_aliases(
        self, node: QdrantNode, spec: CollectionSpec, managed: tuple[str, ...]
    ) -> tuple[str, ...]:
        """Point declared aliases here; drop only aliases this resource created earlier."""
        actual = await self.qdrant.list_aliases(node)
        name = spec.collection_name
        actions: list[JsonDict] = [
            {"create_alias": {"collection_name": name, "alias_name": alias}}
            for alias in spec.aliases
            if actual.get(alias) != name
        ] + [
            {"delete_alias": {"alias_name": alias}}
            for alias in managed
            if alias not in spec.aliases and actual.get(alias) == name
        ]
        if actions:
            await self.qdrant.update_aliases(node, actions)
        return tuple(sorted(spec.aliases))

    @staticmethod
    def status_for(
        spec: CollectionSpec,
        generation: int | None,
        current: CollectionStatus,
        info: Mapping[str, Any],
        phase: CollectionPhase,
        reason: str,
        message: str,
    ) -> CollectionStatus:
        ready = phase == CollectionPhase.READY
        return CollectionStatus(
            phase=phase,
            collection_name=spec.collection_name,
            health=info.get("status"),
            points_count=info.get("points_count"),
            indexed_vectors_count=info.get("indexed_vectors_count"),
            segments_count=info.get("segments_count"),
            payload_indexes=current.payload_indexes,
            aliases=current.aliases,
            shard_keys=current.shard_keys,
            error=None if ready else message,
            observed_generation=generation,
            conditions=tuple(
                set_condition(
                    current.conditions,
                    Condition(
                        type="Ready",
                        status=ConditionStatus.TRUE if ready else ConditionStatus.FALSE,
                        last_transition_time=now_utc(),
                        reason=reason,
                        message=message,
                    ),
                )
            ),
        )


@dataclass
class DeleteCollection:
    qdrant: QdrantPort
    kubernetes: KubernetesPort
    allow_cross_namespace: bool = True

    async def execute(self, spec: CollectionSpec) -> bool:
        """Drop the collection when the policy says so. Returns whether it was dropped."""
        if spec.deletion_policy == DeletionPolicy.RETAIN:
            return False
        try:
            connection = await ResolveCluster(self.kubernetes, self.allow_cross_namespace).execute(
                spec.cluster_ref, spec.namespace
            )
        except ClusterNotFoundError:
            return False
        await self.qdrant.delete_collection(connection.service, spec.collection_name)
        return True


@dataclass
class IssueAccessKey:
    """Sign a Qdrant RBAC token with the cluster's API key and keep it in a Secret.

    The token is re-issued when the spec changes, when the cluster's API key changes, when
    the Secret disappears, or when the renewal time is reached.
    """

    kubernetes: KubernetesPort
    token: TokenPort
    allow_cross_namespace: bool = True

    async def execute(
        self,
        spec: AccessKeySpec,
        generation: int | None,
        current: AccessKeyStatus,
        owner: Mapping[str, Any],
        now: datetime,
    ) -> AccessKeyStatus:
        resolver = ResolveCluster(self.kubernetes, self.allow_cross_namespace)
        try:
            cluster = await resolver.load_cluster(spec.cluster_ref, spec.namespace)
        except PermissionError as error:
            return self.blocked(current, generation, "CrossNamespaceDenied", str(error))
        if not cluster.api_key.jwt_rbac:
            return self.blocked(
                current, generation, "JwtRbacDisabled", "cluster spec.apiKey.jwtRbac is false"
            )
        if not cluster.api_key_secret_refs():
            return self.blocked(current, generation, "ApiKeyMissing", "cluster has no apiKey")

        api_key = await resolver.read_api_key(cluster)
        if not api_key:
            return self.blocked(current, generation, "ApiKeyMissing", "cluster has no apiKey")
        fingerprint = key_fingerprint(api_key)
        if current.token_current(generation, fingerprint, await self.secret_present(spec), now):
            return current

        try:
            await self.kubernetes.apply_secret(
                spec.secret_name,
                spec.namespace,
                {
                    TOKEN_SECRET_KEY: self.token.sign(spec.claims(now), api_key),
                    URL_SECRET_KEY: cluster.service_url(),
                },
                owner_reference(owner),
            )
        except PermissionError as error:
            return self.blocked(current, generation, "SecretNotOwned", str(error))
        return AccessKeyStatus(
            phase=AccessKeyPhase.READY,
            secret_ref=spec.token_secret_ref(),
            issued_at=now,
            expires_at=spec.expires_at(now),
            renew_at=spec.renew_at(now),
            key_fingerprint=fingerprint,
            observed_generation=generation,
            conditions=tuple(
                set_condition(
                    current.conditions,
                    Condition(
                        type="Ready",
                        status=ConditionStatus.TRUE,
                        last_transition_time=now,
                        reason="TokenIssued",
                        message=f"Token written to secret {spec.secret_name}",
                    ),
                )
            ),
        )

    async def secret_present(self, spec: AccessKeySpec) -> bool:
        try:
            await self.kubernetes.get_secret_value(spec.token_secret_ref())
        except KeyError:
            return False
        return True

    @staticmethod
    def blocked(
        current: AccessKeyStatus, generation: int | None, reason: str, message: str
    ) -> AccessKeyStatus:
        return replace(
            current,
            phase=AccessKeyPhase.PENDING,
            error=message,
            observed_generation=generation,
            conditions=tuple(
                set_condition(
                    current.conditions,
                    Condition(
                        type="Ready",
                        status=ConditionStatus.FALSE,
                        last_transition_time=now_utc(),
                        reason=reason,
                        message=message,
                    ),
                )
            ),
        )


@dataclass
class ExecuteMigration:
    """Copy collections point by point from any Qdrant into a managed cluster.

    Scroll pages on the source are upserted on the target, grouped by the shard key each point
    lands under (its source key by default, or a fixed key / payload field from spec.target).
    Missing target collections are created from the source configuration and payload schema,
    shard and replication counts left to the target cluster unless the spec overrides them.
    Progress and the scroll offset are recorded in status, so a re-run after an interruption
    resumes where it stopped; upserts are idempotent by point id.
    """

    qdrant: QdrantPort
    kubernetes: KubernetesPort
    allow_cross_namespace: bool = True

    async def execute(
        self, spec: MigrationSpec, ref: ResourceRef, current: MigrationStatus
    ) -> MigrationStatus:
        start_time = current.start_time or now_utc()
        source = await self.resolve_source(spec)
        target = (
            await ResolveCluster(self.kubernetes, self.allow_cross_namespace).execute(
                spec.target_cluster_ref, spec.namespace
            )
        ).service
        if not await self.qdrant.ready(target):
            raise ClusterNotReadyError(f"QdrantCluster {spec.target_cluster_ref.name} not ready")

        names = spec.select_collections(await self.qdrant.list_collections(source))
        collections = [await self.plan_collection(spec, source, current, name) for name in names]
        running = MigrationStatus(
            phase=MigrationPhase.RUNNING,
            start_time=start_time,
            source=spec.source.description,
            collections=tuple(collections),
        )
        await self.kubernetes.patch_status(ref, running.to_dict())

        for index, collection in enumerate(collections):
            if collection.status == MigrationPhase.COMPLETED:
                continue
            report = partial(self.report_progress, ref, running, collections, index)
            collections[index] = await self.migrate_collection(
                spec, source, target, collection, report
            )
            await self.kubernetes.patch_status(
                ref, replace(running, collections=tuple(collections)).to_dict()
            )

        failed = [c for c in collections if c.status == MigrationPhase.FAILED]
        completion_time = now_utc()
        return MigrationStatus(
            phase=MigrationPhase.FAILED if failed else MigrationPhase.COMPLETED,
            start_time=start_time,
            completion_time=completion_time,
            source=spec.source.description,
            collections=tuple(collections),
            error=failed[0].error if failed else None,
            conditions=(
                Condition(
                    type="Complete",
                    status=ConditionStatus.FALSE if failed else ConditionStatus.TRUE,
                    last_transition_time=completion_time,
                    reason="MigrationFailed" if failed else "MigrationCompleted",
                    message=f"Copied {len(collections) - len(failed)}/{len(collections)}",
                ),
            ),
        )

    async def plan_collection(
        self, spec: MigrationSpec, source: QdrantNode, current: MigrationStatus, name: str
    ) -> CollectionMigration:
        """A fresh entry, or the previous run's so a finished copy is kept and a partial resumes."""
        previous = current.resume_point(name)
        if previous and previous.status == MigrationPhase.COMPLETED:
            return previous
        return CollectionMigration(
            name=name,
            target_name=spec.target_name(name),
            status=MigrationPhase.PENDING,
            points_total=await self.qdrant.count_points(source, name),
            points_copied=previous.points_copied if previous else 0,
            offset=previous.offset if previous else None,
        )

    async def report_progress(
        self,
        ref: ResourceRef,
        running: MigrationStatus,
        collections: list[CollectionMigration],
        index: int,
        copied: int,
        offset: Any,
    ) -> None:
        collections[index] = replace(
            collections[index], status=MigrationPhase.RUNNING, points_copied=copied, offset=offset
        )
        await self.kubernetes.patch_status(
            ref, replace(running, collections=tuple(collections)).to_dict()
        )

    async def resolve_source(self, spec: MigrationSpec) -> QdrantNode:
        if spec.source.cluster_ref:
            return (
                await ResolveCluster(self.kubernetes, self.allow_cross_namespace).execute(
                    spec.source.cluster_ref, spec.namespace
                )
            ).service
        endpoint = spec.source.endpoint
        if not endpoint:
            raise ValueError("QdrantMigration source has neither clusterRef nor endpoint")
        api_key = (
            await self.kubernetes.get_secret_value(endpoint.api_key_ref)
            if endpoint.api_key_ref
            else None
        )
        ca_cert = (
            await self.kubernetes.get_secret_value(endpoint.ca_ref) if endpoint.ca_ref else None
        )
        return QdrantNode(endpoint.url, api_key, ca_cert)

    async def migrate_collection(
        self,
        spec: MigrationSpec,
        source: QdrantNode,
        target: QdrantNode,
        collection: CollectionMigration,
        report: Callable[[int, Any], Awaitable[None]],
    ) -> CollectionMigration:
        try:
            shard_keys = await self.ensure_target_collection(spec, source, target, collection)
            copied = await self.copy_points(spec, source, target, collection, shard_keys, report)
        except Exception as error:
            return replace(collection, status=MigrationPhase.FAILED, error=str(error))
        return replace(
            collection, status=MigrationPhase.COMPLETED, points_copied=copied, offset=None
        )

    async def ensure_target_collection(
        self,
        spec: MigrationSpec,
        source: QdrantNode,
        target: QdrantNode,
        collection: CollectionMigration,
    ) -> set[Any] | None:
        """Create or check the target; returns its shard keys, or None for auto sharding."""
        info = await self.qdrant.collection_info(source, collection.name)
        config: Mapping[str, Any] = info["config"]
        schema: Mapping[str, Any] = info.get("payload_schema", {})
        exists = await self.qdrant.collection_exists(target, collection.target_name)
        if not exists and not spec.create_missing:
            raise LookupError(
                f"Collection {collection.target_name} missing on target and createMissing is false"
            )
        if not exists:
            await self.qdrant.create_collection(
                target, collection.target_name, create_body_from_config(config, spec.target)
            )
        target_info = await self.qdrant.collection_info(target, collection.target_name)
        target_config: Mapping[str, Any] = target_info["config"]
        if not is_subset(vector_layout(config), vector_layout(target_config)) or not (
            sparse_vector_names(config) <= sparse_vector_names(target_config)
        ):
            raise ValueError(
                f"Collection {collection.target_name} on the target has different vector "
                "sizes or distances than the source"
            )
        if not exists or spec.ensure_payload_indexes:
            target_schema: Mapping[str, Any] = target_info.get("payload_schema", {})
            for field_name, field_schema in payload_indexes_from_schema(schema):
                if field_name in target_schema:
                    continue
                await self.qdrant.create_payload_index(
                    target, collection.target_name, field_name, field_schema
                )
        if target_config.get("params", {}).get("sharding_method") != "custom":
            return None
        return set(await self.qdrant.list_shard_keys(target, collection.target_name))

    async def ensure_shard_key(
        self,
        spec: MigrationSpec,
        target: QdrantNode,
        collection: CollectionMigration,
        shard_keys: set[Any] | None,
        shard_key: Any,
    ) -> None:
        """Create a shard key on a custom-sharded target the first time a point needs it."""
        if shard_keys is None or shard_key is None or shard_key in shard_keys:
            return
        await self.qdrant.create_shard_key(
            target,
            collection.target_name,
            {"shard_key": shard_key, **spec.target.shard_key_params()},
        )
        shard_keys.add(shard_key)

    @staticmethod
    def route_page(
        spec: MigrationSpec, points: list[JsonDict], shard_keys: set[Any] | None
    ) -> dict[Any, list[JsonDict]]:
        """Per-key groups for a custom-sharded target; one keyless upsert otherwise."""
        if shard_keys is None:
            return {None: [to_point_struct(p) for p in points]}
        return group_by_shard_key(points, spec.target)

    async def copy_points(
        self,
        spec: MigrationSpec,
        source: QdrantNode,
        target: QdrantNode,
        collection: CollectionMigration,
        shard_keys: set[Any] | None,
        report: Callable[[int, Any], Awaitable[None]],
    ) -> int:
        offset: Any = collection.offset
        copied = collection.points_copied if collection.offset is not None else 0
        batches = 0
        while True:
            points, offset = await self.qdrant.scroll_points(
                source, collection.name, offset, spec.batch_size
            )
            if not points:
                return copied
            for shard_key, group in self.route_page(spec, points, shard_keys).items():
                await self.ensure_shard_key(spec, target, collection, shard_keys, shard_key)
                await self.qdrant.upsert_points(target, collection.target_name, group, shard_key)
            copied += len(points)
            batches += 1
            if offset is None:
                return copied
            if batches % PROGRESS_EVERY_BATCHES == 0:
                await report(copied, offset)
            if spec.batch_delay_ms:
                await asyncio.sleep(spec.batch_delay_ms / 1000)
