# Running a cluster

A `QdrantCluster` describes one Helm release of the qdrant chart. This
chapter walks the spec top to bottom; the
[reference](../reference/qdrantcluster.md) has every field with its default,
and [Helm values the operator renders](../reference/helm-values.md) shows
what each field becomes.

## Version and image

```yaml
spec:
  version: v1.20.2
  image:
    repository: docker.io/qdrant/qdrant
    pullPolicy: IfNotPresent
```

`version` is required and pins both the Qdrant image tag and the chart
version: the operator passes it, without the leading `v`, as `--version` to
Helm and lets the chart's `appVersion` pick the image tag. The chart and
Qdrant release in lockstep, so every Qdrant release has a chart of the same
number. `image.repository` points at a mirror; the tag always follows
`version`.

## Replicas and distributed mode

```yaml
spec:
  replicas: 3
  cluster:
    enabled: true
    p2p:
      port: 6335
      enableTls: false
```

`cluster.enabled` defaults to `true`, and the API server rejects
`replicas > 1` with `cluster.enabled: false`, because a multi-pod StatefulSet
of stand-alone nodes would not form a cluster. Scaling up adds pods that join
through the p2p port. By default scaling down only lowers the StatefulSet's
replica count, and Qdrant does not move shards off a node by itself. Before
lowering it the operator checks whether any pod being removed holds the only
replica of a shard. If one does, the scale-down is held back: `Progressing`
turns `False` with reason `ScaleDownBlocked` naming the shards, a `Warning`
event is recorded, and the check repeats on every pass, so the scale-down goes
ahead once the shards have moved. To scale down anyway, annotate the cluster
`qdrant.io/allow-unsafe-scale-down=true`; the shards on the removed pods are
then unavailable until you scale back up, and the `ScaleDownUnsafe` condition
names them. Set `scaling.drainOnScaleDown: true` to have the operator move
every shard replica off the pods being removed (to the remaining peers with
the fewest replicas), wait for the transfers, remove those peers from
consensus and only then lower the count. A replica that is not `Active` and
has no healthy copy elsewhere blocks the drain (`ScalingDown` condition,
reason `ShardsUnsafe`). Once the count is lowered the operator deletes the
PersistentVolumeClaims of the removed pods: their peers have left the cluster,
and a later scale-up that reused such a volume would start a pod that passes
its readiness probe but belongs to no cluster. Without `drainOnScaleDown` the
claims stay, because the removed pods' peers are still members and may hold
the only copy of a shard.

`scaling.rebalance: true` makes the operator keep shard replicas even once
the StatefulSet is settled: it drops replicas beyond a collection's
replication factor (a restore recovers every node's snapshot and can leave
one replica too many), replicates shards that are short of it, and moves
replicas from the busiest to the idlest peer while their counts differ by more
than one, which spreads shards onto pods added by a scale-up. It issues at
most one operation per collection and per peer at a time and reports progress
in the `Rebalancing` condition.

The operator looks for dead peers every minute: a peer left over at the
address of a pod that reports another peer id, or beyond the replica count.
It reports them in the `DeadPeers` condition, with reason `DeadPeersFound`,
or `ShardsLost` when one holds the only copy of a shard. With
`scaling.removeDeadPeers: true` it also repairs them, which handles pods
rebuilt on an empty volume: when every pod is ready, the operator replicates
a dead peer's shards from Active replicas up to the collections' replication
factor and then force-removes the dead peer. A pod whose volume was lost does not get
that far on its own: Qdrant refuses to join with "peer URI ... already used by
peer N which still has shards" and the pod crash-loops. The operator reads
that error from the pod's previous log and repairs peer N the same way, after
which the pod joins. A peer is never called dead because its pod is merely
unreachable or crashing for another reason.

`Ready` counts ready pods; it does not say whether every shard can be served.
On every observe pass the operator asks each pod for its peer id, lists the
shards of every collection on one pod that answers, and sets the
`ShardsAvailable` condition. A shard counts as available only when it has an
`Active` replica on a peer whose pod answers: Qdrant keeps reporting a
replica on a removed or silent peer as `Active`, so the replica state alone
does not tell. When no pod answers the condition keeps its last value.

## Deletion

Deleting a `QdrantCluster` uninstalls the Helm release. The PersistentVolumeClaims
stay unless `persistence.reclaimPolicy: Delete` is set, in which case the
operator deletes every PVC of the release as well.

## Availability

A PodDisruptionBudget is created for clusters with more than one replica
(`podDisruptionBudget.maxUnavailable: 1`; set `enabled`, `maxUnavailable` or
`minAvailable` to change it). Pods are spread over nodes with
`topologySpread.hostname` (`maxSkew: 1`, `ScheduleAnyway`); enable
`topologySpread.zone` for zones, or give `topologySpread.constraints` to
replace the generated list (`[]` turns spreading off). `minReadySeconds` makes
the rolling update wait after a pod turns Ready.

## Persistence

```yaml
spec:
  persistence:
    size: 50Gi
    storageClassName: fast-ssd
    accessModes: [ReadWriteOnce]
  snapshotPersistence:
    enabled: true
    size: 50Gi
```

Each pod gets a PersistentVolumeClaim from the StatefulSet's claim template.
`persistence.size` and `snapshotPersistence.size` can grow but not shrink; the
API server rejects a smaller value. On an increase the operator patches each
PVC, orphan-deletes the StatefulSet (the pods keep running) and lets Helm
recreate it with the new claim template. The storage class must allow volume
expansion, otherwise the PVC patch fails and the reconcile retries.
`storageClassName` stays immutable.

`snapshotPersistence` gives each pod a second volume for the snapshots Qdrant
writes before the operator streams them out. Without it, snapshots are written to
the data volume, so leave headroom equal to your largest collection's shards
on a node, or turn this on. Size it for the snapshot of one node, which is a
full copy of that node's shards: for a 1M point collection of 4096-dimension
float vectors that is more than 10Gi. The default is 10Gi. Switching it on or
off for an existing cluster recreates the StatefulSet the same way a resize
does; pods pick up the new volume when they roll.

## Resources and scheduling

```yaml
spec:
  resources:
    requests: {cpu: "2", memory: 8Gi}
    limits: {cpu: "4", memory: 8Gi}
  nodeSelector:
    workload: vector-search
  tolerations:
    - {key: dedicated, operator: Equal, value: qdrant, effect: NoSchedule}
  affinity:
    podAntiAffinity:
      requiredDuringSchedulingIgnoredDuringExecution:
        - topologyKey: kubernetes.io/hostname
          labelSelector:
            matchLabels: {app.kubernetes.io/name: qdrant}
```

`resources`, `nodeSelector`, `tolerations` and `affinity` pass straight
through to the chart. Qdrant holds its HNSW graphs in memory, so memory
requests should track the indexed vectors; the chart sets no default
requests.

## Pod security and other pod settings

```yaml
spec:
  image:
    unprivileged: true          # the -unprivileged image; no root init container
    pullSecrets: [{name: registry-credentials}]
  podSecurityContext:
    runAsNonRoot: true
    seccompProfile: {type: RuntimeDefault}
  containerSecurityContext:
    capabilities: {drop: [ALL]}
    seccompProfile: {type: RuntimeDefault}
  priorityClassName: search-critical
  env:
    - name: QDRANT__LOG_LEVEL
      value: DEBUG
  serviceAccount:
    annotations:
      eks.amazonaws.com/role-arn: arn:aws:iam::123456789012:role/qdrant
  sidecarContainers:
    - name: log-shipper
      image: fluent/fluent-bit:3.2
  additionalVolumes:
    - {name: cache, emptyDir: {sizeLimit: 1Gi}}
  additionalVolumeMounts:
    - {name: cache, mountPath: /cache}
```

The block above is what a namespace that enforces the
[restricted Pod Security Standard](https://kubernetes.io/docs/concepts/security/pod-security-standards/#restricted)
needs. The chart already runs Qdrant as user 1000 with a read-only root
filesystem and no privilege escalation; the two security contexts add the
seccomp profile and drop all capabilities. `image.unprivileged` switches to
Qdrant's `-unprivileged` image, which removes the chart's
`ensure-dir-ownership` init container: that container runs `chown` as root
and the restricted standard rejects it. On an existing cluster that init
container has already given the volumes to user 1000 and group 3000, so the
switch only restarts the pods. Sidecar containers must meet the same
standard.

Both security contexts are merged over the chart's defaults (`fsGroup: 3000`
for the pod, user 1000 and the read-only root filesystem for the container),
so a field you leave out keeps the chart's value. `env` entries are added to
the Qdrant container after the operator's own; Qdrant reads `QDRANT__`
variables as configuration, which is the way to take a setting from a Secret
(`valueFrom.secretKeyRef`). `serviceAccount.annotations` go on the
ServiceAccount the chart creates for the pods, named `qdrant-<name>`. Backups
and restores do not need them: the operator, not Qdrant, talks to the bucket.
They matter when `config` points Qdrant's own snapshot storage at S3.
`sidecarContainers` run in every pod next to Qdrant; `additionalVolumes`
follow the TLS volume when TLS is on.

Every one of these fields is left out of the Helm values while it is unset,
so adding them to the API did not change the release of an existing cluster.

## Service

```yaml
spec:
  service:
    type: LoadBalancer
    annotations:
      service.beta.kubernetes.io/aws-load-balancer-type: nlb
```

The chart creates a Service named `qdrant-<name>` with the HTTP port 6333,
the gRPC port 6334 and, in distributed mode, the p2p port. A headless Service
`qdrant-<name>-headless` gives each pod a stable DNS name; the operator uses
it to reach individual nodes for snapshots. `status.endpoint` holds the
in-cluster HTTP URL of the client Service.

## Metrics

```yaml
spec:
  metrics:
    enabled: true
    serviceMonitor:
      enabled: true
      interval: 15s
      labels: {release: kube-prometheus-stack}
```

Qdrant always serves `/metrics`. What `metrics` controls is the
ServiceMonitor the chart renders for the Prometheus operator: it is created
only when both `metrics.enabled` and `serviceMonitor.enabled` are true, and
the `monitoring.coreos.com` CRDs must exist on the cluster or the Helm
release fails.

## Extra chart configuration

```yaml
spec:
  config:
    storage:
      performance:
        optimizer_cpu_budget: 2
    log_level: INFO
```

`config` is merged into the chart's `config` value, which becomes Qdrant's
`config/production.yaml`. The operator writes `cluster.enabled`, the p2p
settings, `service.enable_tls` and the TLS certificate paths into the same
map first, and your `config` wins on conflicts. Anything Qdrant's
configuration file accepts goes here.

## Status and phases

| Phase | Meaning |
|---|---|
| `Pending` | First Helm install applied, StatefulSet not yet fully ready |
| `Upgrading` | Spec changed on an existing release, rollout in progress |
| `Running` | `readyReplicas` equals `replicas` |

The `Progressing` condition turns `True` with reason `HelmReleaseApplied`
whenever the operator applies the release and `False` with `RolloutComplete`
once the StatefulSet is ready. The `Ready` condition reports
`AllReplicasReady` or `ReplicasNotReady` with the ready count in its message.
The operator re-reads the StatefulSet every thirty seconds.

## Deleting

Deleting a `QdrantCluster` runs `helm uninstall --wait` on its release. The
chart's PersistentVolumeClaims stay behind, as StatefulSet claims do; delete
them yourself once you are sure. Backups referencing the cluster keep their
data in the bucket.
