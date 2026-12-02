package usecases

import (
	"context"

	"github.com/4thel00z/qdrant-operator/internal/domain"
	"github.com/4thel00z/qdrant-operator/internal/ports"
)

// CheckShardAvailability sets ShardsAvailable from whether every shard has an Active replica on a peer whose pod
// answers. Qdrant keeps listing a replica on a removed or silent peer as Active, so the state alone does not
// tell. A standalone node, a cluster no pod of answers, or a failed lookup or survey leaves the condition as it
// was; Ready and the operator log cover those.
type CheckShardAvailability struct {
	Qdrant     ports.Qdrant
	Kubernetes ports.Kubernetes
	Clock      Clock
}

func (c CheckShardAvailability) Execute(ctx context.Context, spec domain.ClusterSpec, current domain.ClusterStatus) (domain.ClusterStatus, error) {
	if !spec.Distributed.Enabled {
		return current, nil
	}
	connection, err := ResolveCluster{Kubernetes: c.Kubernetes}.Connect(ctx, spec)
	if err != nil {
		return current, nil
	}
	running := []uint64{}
	answering := []domain.QdrantNode{}
	for _, node := range connection.Nodes {
		topology, err := c.Qdrant.ClusterTopology(ctx, node)
		if err != nil {
			continue
		}
		running = append(running, topology.PeerID)
		answering = append(answering, node)
	}
	if len(answering) == 0 {
		return current, nil
	}
	survey, err := SurveyCollections(ctx, c.Qdrant, answering[0])
	if err != nil {
		return current, nil
	}
	unavailable := domain.UnavailableShards(survey, running)
	if len(unavailable) == 0 {
		return withProgress(c.Clock, current, "ShardsAvailable", true, "AllShardsAvailable", "every shard has an Active replica on a running pod"), nil
	}
	return withProgress(c.Clock, current, "ShardsAvailable", false, "ShardsUnavailable", "no Active replica on a running pod: "+joinLimited(describeShards(unavailable), 10)), nil
}

func describeShards(shards []domain.ShardLoss) []string {
	described := make([]string, 0, len(shards))
	for _, shard := range shards {
		described = append(described, shard.Describe())
	}
	return described
}
