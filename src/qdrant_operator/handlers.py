"""Kopf handlers: translate Kubernetes events into use case calls and status patches."""

import logging
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC
from datetime import datetime
from typing import Any

import kopf

from qdrant_operator.container import Container
from qdrant_operator.container import is_transient_error
from qdrant_operator.domain import ACCESS_KEYS
from qdrant_operator.domain import BACKUPS
from qdrant_operator.domain import CLUSTERS
from qdrant_operator.domain import COLLECTIONS
from qdrant_operator.domain import GROUP
from qdrant_operator.domain import MIGRATIONS
from qdrant_operator.domain import RESTORES
from qdrant_operator.domain import SCHEDULES
from qdrant_operator.domain import VERSION
from qdrant_operator.domain import AccessKeyPhase
from qdrant_operator.domain import AccessKeySpec
from qdrant_operator.domain import AccessKeyStatus
from qdrant_operator.domain import BackupPhase
from qdrant_operator.domain import BackupScheduleSpec
from qdrant_operator.domain import BackupScheduleStatus
from qdrant_operator.domain import BackupSpec
from qdrant_operator.domain import BackupStatus
from qdrant_operator.domain import ClusterPhase
from qdrant_operator.domain import ClusterSpec
from qdrant_operator.domain import ClusterStatus
from qdrant_operator.domain import CollectionPhase
from qdrant_operator.domain import CollectionSpec
from qdrant_operator.domain import CollectionStatus
from qdrant_operator.domain import Condition
from qdrant_operator.domain import ConditionStatus
from qdrant_operator.domain import MigrationPhase
from qdrant_operator.domain import MigrationSpec
from qdrant_operator.domain import MigrationStatus
from qdrant_operator.domain import ResourceKind
from qdrant_operator.domain import ResourceRef
from qdrant_operator.domain import RestorePhase
from qdrant_operator.domain import RestoreSpec
from qdrant_operator.domain import RestoreStatus
from qdrant_operator.domain import set_condition

FINALIZER = f"{GROUP}/finalizer"
CLUSTER_OBSERVE_INTERVAL = 30.0
SCHEDULE_TICK_INTERVAL = 60.0
COLLECTION_RECONCILE_INTERVAL = 60.0
ACCESS_KEY_RENEW_INTERVAL = 60.0
BACKUP_EXPIRY_INTERVAL = 300.0
RETRY_DELAY_SECONDS = 30.0
TIMER_IDLE_SECONDS = 30.0

# Kopf's decorator stubs require all 9+ kwargs as positional params; bind untyped decorator aliases
# so every handler body still gets full strict pyright checking.
on: Any = kopf.on
timer: Any = kopf.timer

runtime_container: Container | None = None


def active_container() -> Container:
    global runtime_container
    if runtime_container is None:
        runtime_container = Container.from_env()
    return runtime_container


def set_container(container: Container | None) -> None:
    global runtime_container
    runtime_container = container


def resource_ref(kind: ResourceKind, meta: Mapping[str, Any]) -> ResourceRef:
    return ResourceRef(kind, meta["name"], meta["namespace"])


def ready_condition(reason: str, message: str) -> Condition:
    return Condition(
        type="Ready",
        status=ConditionStatus.FALSE,
        last_transition_time=datetime.now(UTC),
        reason=reason,
        message=message,
    )


@on.startup()
async def configure(settings: kopf.OperatorSettings, **_: Any) -> None:
    settings.persistence.finalizer = FINALIZER
    settings.persistence.progress_storage = kopf.AnnotationsProgressStorage(prefix=GROUP)
    settings.persistence.diffbase_storage = kopf.AnnotationsDiffBaseStorage(
        prefix=GROUP, key="last-applied-spec"
    )
    settings.posting.level = logging.INFO
    container = Container.from_env()
    set_container(container)
    await container.startup()


@on.cleanup()
async def shutdown(**_: Any) -> None:
    if runtime_container is not None:
        await runtime_container.close()
        set_container(None)


@on.probe(id="ready")
def ready(**_: Any) -> str:
    return "ok"


@on.create(GROUP, VERSION, CLUSTERS.plural)
@on.update(GROUP, VERSION, CLUSTERS.plural, field="spec")
@on.resume(GROUP, VERSION, CLUSTERS.plural)
async def reconcile_cluster(
    spec: Mapping[str, Any],
    meta: Mapping[str, Any],
    status: Mapping[str, Any],
    body: Mapping[str, Any],
    patch: kopf.Patch,
    reason: Any,
    logger: Any,
    **_: Any,
) -> None:
    cluster = ClusterSpec.from_dict(spec, meta)
    current = ClusterStatus.from_dict(status)
    try:
        result = (
            await active_container()
            .reconcile_cluster()
            .execute(
                cluster,
                meta.get("generation"),
                current,
                owner=body,
                resume=reason == kopf.Reason.RESUME,
            )
        )
    except Exception as error:
        conditions = set_condition(
            current.conditions,
            ready_condition("ReconcileFailed", str(error)),
        )
        conditions = set_condition(
            conditions,
            Condition(
                type="Progressing",
                status=ConditionStatus.FALSE,
                last_transition_time=datetime.now(UTC),
                reason="ReconcileFailed",
                message=str(error),
            ),
        )
        patch.status.update(
            replace(current, phase=ClusterPhase.FAILED, conditions=tuple(conditions)).to_dict()
        )
        if is_transient_error(error):
            raise kopf.TemporaryError(str(error), delay=RETRY_DELAY_SECONDS) from error
        raise kopf.PermanentError(f"Cluster reconcile failed: {error}") from error
    if result == current:
        return
    patch.status.update(result.to_dict())
    logger.info(f"Helm release {cluster.release_name} applied; phase {result.phase.value}")


@timer(GROUP, VERSION, CLUSTERS.plural, interval=CLUSTER_OBSERVE_INTERVAL, initial_delay=10.0)
async def observe_cluster(
    spec: Mapping[str, Any],
    meta: Mapping[str, Any],
    status: Mapping[str, Any],
    patch: kopf.Patch,
    **_: Any,
) -> None:
    cluster = ClusterSpec.from_dict(spec, meta)
    current = ClusterStatus.from_dict(status)
    result = await active_container().observe_cluster().execute(cluster, current)
    if result == current:
        return
    patch.status.update(result.to_dict())


@on.delete(GROUP, VERSION, CLUSTERS.plural)
async def delete_cluster(
    spec: Mapping[str, Any],
    meta: Mapping[str, Any],
    status: Mapping[str, Any],
    patch: kopf.Patch,
    logger: Any,
    **_: Any,
) -> None:
    cluster = ClusterSpec.from_dict(spec, meta)
    current = ClusterStatus.from_dict(status)
    patch.status.update(replace(current, phase=ClusterPhase.TERMINATING).to_dict())
    await active_container().delete_cluster().execute(cluster)
    logger.info(f"Helm release {cluster.release_name} removed")


@on.create(GROUP, VERSION, BACKUPS.plural)
async def execute_backup(
    spec: Mapping[str, Any],
    meta: Mapping[str, Any],
    status: Mapping[str, Any],
    patch: kopf.Patch,
    logger: Any,
    **_: Any,
) -> None:
    ref = resource_ref(BACKUPS, meta)
    current = BackupStatus.from_dict(status)
    try:
        backup = BackupSpec.from_dict(spec, meta)
        result = await active_container().execute_backup().execute(backup, ref)
    except Exception as error:
        if is_transient_error(error):
            raise kopf.TemporaryError(str(error), delay=RETRY_DELAY_SECONDS) from error
        patch.status.update(replace(current, phase=BackupPhase.FAILED, error=str(error)).to_dict())
        raise kopf.PermanentError(f"Backup failed: {error}") from error
    patch.status.update(result.to_dict())
    logger.info(f"Backup {result.phase.value}: {result.s3_path} ({result.total_size})")


@on.delete(GROUP, VERSION, BACKUPS.plural)
async def delete_backup(
    spec: Mapping[str, Any], meta: Mapping[str, Any], logger: Any, **_: Any
) -> None:
    backup = BackupSpec.from_dict(spec, meta)
    try:
        deleted = await active_container().delete_backup_data().execute(backup)
    except KeyError as error:
        logger.warning(f"Leaving backup data in place, credentials unavailable: {error}")
        return
    logger.info(f"Deleted {deleted} objects under {backup.storage.uri(backup.name)}")


def has_expiry(status: Mapping[str, Any], **_: Any) -> bool:
    return bool(status.get("expiresAt"))


@timer(
    GROUP,
    VERSION,
    BACKUPS.plural,
    interval=BACKUP_EXPIRY_INTERVAL,
    when=has_expiry,
)
async def expire_backup(
    meta: Mapping[str, Any], status: Mapping[str, Any], logger: Any, **_: Any
) -> None:
    ref = resource_ref(BACKUPS, meta)
    expired = (
        await active_container()
        .expire_backup()
        .execute(ref, BackupStatus.from_dict(status), datetime.now(UTC))
    )
    if expired:
        logger.info(f"Backup {meta['name']} passed retentionDays and was deleted")


@on.create(GROUP, VERSION, RESTORES.plural)
async def execute_restore(
    spec: Mapping[str, Any],
    meta: Mapping[str, Any],
    status: Mapping[str, Any],
    patch: kopf.Patch,
    logger: Any,
    **_: Any,
) -> None:
    ref = resource_ref(RESTORES, meta)
    current = RestoreStatus.from_dict(status)
    try:
        restore = RestoreSpec.from_dict(spec, meta)
        result = await active_container().execute_restore().execute(restore, ref)
    except Exception as error:
        if is_transient_error(error):
            raise kopf.TemporaryError(str(error), delay=RETRY_DELAY_SECONDS) from error
        patch.status.update(replace(current, phase=RestorePhase.FAILED, error=str(error)).to_dict())
        raise kopf.PermanentError(f"Restore failed: {error}") from error
    patch.status.update(result.to_dict())
    logger.info(f"Restore {result.phase.value} from {result.source_backup}")


@on.create(GROUP, VERSION, SCHEDULES.plural)
@on.update(GROUP, VERSION, SCHEDULES.plural, field="spec")
@on.resume(GROUP, VERSION, SCHEDULES.plural)
@timer(
    GROUP,
    VERSION,
    SCHEDULES.plural,
    interval=SCHEDULE_TICK_INTERVAL,
    idle=TIMER_IDLE_SECONDS,
)
async def process_schedule(
    spec: Mapping[str, Any],
    meta: Mapping[str, Any],
    status: Mapping[str, Any],
    body: Mapping[str, Any],
    patch: kopf.Patch,
    logger: Any,
    **_: Any,
) -> None:
    current = BackupScheduleStatus.from_dict(status)
    try:
        schedule = BackupScheduleSpec.from_dict(spec, meta)
        result = (
            await active_container()
            .process_schedule()
            .execute(schedule, current, body, datetime.now(UTC))
        )
    except ValueError as error:
        conditions = set_condition(current.conditions, ready_condition("InvalidSpec", str(error)))
        patch.status.update(replace(current, conditions=tuple(conditions)).to_dict())
        logger.warning(f"Schedule {meta['name']} has an invalid spec: {error}")
        return
    except Exception as error:
        if is_transient_error(error):
            raise kopf.TemporaryError(str(error), delay=RETRY_DELAY_SECONDS) from error
        raise
    if result.active_backup and result.active_backup != current.active_backup:
        logger.info(f"Scheduled backup {result.active_backup} created")
    patch.status.update(result.to_dict())


@on.create(GROUP, VERSION, COLLECTIONS.plural)
@on.update(GROUP, VERSION, COLLECTIONS.plural, field="spec")
@on.resume(GROUP, VERSION, COLLECTIONS.plural)
@timer(
    GROUP,
    VERSION,
    COLLECTIONS.plural,
    interval=COLLECTION_RECONCILE_INTERVAL,
    idle=TIMER_IDLE_SECONDS,
)
async def reconcile_collection(
    spec: Mapping[str, Any],
    meta: Mapping[str, Any],
    status: Mapping[str, Any],
    patch: kopf.Patch,
    logger: Any,
    **_: Any,
) -> None:
    current = CollectionStatus.from_dict(status)
    try:
        collection = CollectionSpec.from_dict(spec, meta)
        result = (
            await active_container()
            .reconcile_collection()
            .execute(collection, meta.get("generation"), current)
        )
    except Exception as error:
        transient = is_transient_error(error)
        conditions = set_condition(
            current.conditions,
            ready_condition("WaitingForDependency" if transient else "ReconcileFailed", str(error)),
        )
        failed = replace(
            current,
            phase=CollectionPhase.PENDING if transient else CollectionPhase.FAILED,
            error=str(error),
            conditions=tuple(conditions),
        )
        patch.status.update(failed.to_dict())
        if transient:
            raise kopf.TemporaryError(str(error), delay=RETRY_DELAY_SECONDS) from error
        raise kopf.PermanentError(f"Collection reconcile failed: {error}") from error
    if result.phase != current.phase:
        detail = result.error or "ok"
        logger.info(f"Collection {result.collection_name} is {result.phase.value}: {detail}")
    if result != current:
        patch.status.update(result.to_dict())


@on.delete(GROUP, VERSION, COLLECTIONS.plural)
async def delete_collection(
    spec: Mapping[str, Any], meta: Mapping[str, Any], logger: Any, **_: Any
) -> None:
    collection = CollectionSpec.from_dict(spec, meta)
    dropped = await active_container().delete_collection().execute(collection)
    verb = "dropped" if dropped else "retained"
    logger.info(f"Collection {collection.collection_name} {verb} on delete")


@on.create(GROUP, VERSION, ACCESS_KEYS.plural)
@on.update(GROUP, VERSION, ACCESS_KEYS.plural, field="spec")
@on.resume(GROUP, VERSION, ACCESS_KEYS.plural)
@timer(
    GROUP,
    VERSION,
    ACCESS_KEYS.plural,
    interval=ACCESS_KEY_RENEW_INTERVAL,
    idle=TIMER_IDLE_SECONDS,
)
async def issue_access_key(
    spec: Mapping[str, Any],
    meta: Mapping[str, Any],
    status: Mapping[str, Any],
    body: Mapping[str, Any],
    patch: kopf.Patch,
    logger: Any,
    **_: Any,
) -> None:
    current = AccessKeyStatus.from_dict(status, meta["namespace"])
    try:
        access_key = AccessKeySpec.from_dict(spec, meta)
        result = (
            await active_container()
            .issue_access_key()
            .execute(access_key, meta.get("generation"), current, body, datetime.now(UTC))
        )
    except Exception as error:
        transient = is_transient_error(error)
        conditions = set_condition(
            current.conditions,
            ready_condition("WaitingForDependency" if transient else "AccessKeyFailed", str(error)),
        )
        failed = replace(
            current,
            phase=AccessKeyPhase.PENDING if transient else AccessKeyPhase.FAILED,
            error=str(error),
            conditions=tuple(conditions),
        )
        patch.status.update(failed.to_dict())
        if transient:
            raise kopf.TemporaryError(str(error), delay=RETRY_DELAY_SECONDS) from error
        raise kopf.PermanentError(f"Access key failed: {error}") from error
    if result == current:
        return
    patch.status.update(result.to_dict())
    if result.issued_at != current.issued_at:
        logger.info(f"Token for {meta['name']} written to secret {access_key.secret_name}")


@on.create(GROUP, VERSION, MIGRATIONS.plural)
async def execute_migration(
    spec: Mapping[str, Any],
    meta: Mapping[str, Any],
    status: Mapping[str, Any],
    patch: kopf.Patch,
    logger: Any,
    **_: Any,
) -> None:
    ref = resource_ref(MIGRATIONS, meta)
    current = MigrationStatus.from_dict(status)
    try:
        migration = MigrationSpec.from_dict(spec, meta)
        result = await active_container().execute_migration().execute(migration, ref, current)
    except Exception as error:
        if is_transient_error(error):
            raise kopf.TemporaryError(str(error), delay=RETRY_DELAY_SECONDS) from error
        patch.status.update(
            replace(current, phase=MigrationPhase.FAILED, error=str(error)).to_dict()
        )
        raise kopf.PermanentError(f"Migration failed: {error}") from error
    patch.status.update(result.to_dict())
    progress = result.progress
    logger.info(
        f"Migration {result.phase.value}: {progress.points_copied}/{progress.points_total} points "
        f"across {progress.collections_total} collections from {result.source}"
    )
