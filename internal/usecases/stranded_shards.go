package usecases

import (
	"context"

	"github.com/4thel00z/qdrant-operator/internal/domain"
	"github.com/4thel00z/qdrant-operator/internal/ports"
)

// CheckStrandedShards clears ScaleDownUnsafe once no shard replica sits on a peer at or beyond the replica
// count. It surveys only while the condition is True and keeps it when the survey fails.
type CheckStrandedShards struct {
	Qdrant     ports.Qdrant
	Kubernetes ports.Kubernetes
	Clock      Clock
}

func (c CheckStrandedShards) Execute(ctx context.Context, spec domain.ClusterSpec, current domain.ClusterStatus) (domain.ClusterStatus, error) {
	condition := domain.FindCondition(current.Conditions, "ScaleDownUnsafe")
	if condition == nil || condition.Status != domain.ConditionTrue {
		return current, nil
	}
	connection, err := ResolveCluster{Kubernetes: c.Kubernetes}.Connect(ctx, spec)
	if err != nil || len(connection.Nodes) == 0 {
		return current, nil
	}
	stranded, err := strandedShardsFromAny(ctx, c.Qdrant, spec, connection.Nodes)
	if err != nil || len(stranded) > 0 {
		return current, nil
	}
	return withProgress(c.Clock, current, "ScaleDownUnsafe", false, "NoStrandedShards", "no shard replica is on a peer beyond the replica count"), nil
}
