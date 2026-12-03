package usecases_test

import (
	"context"
	"testing"

	"github.com/4thel00z/qdrant-operator/internal/domain"
	"github.com/4thel00z/qdrant-operator/internal/fakes"
	"github.com/4thel00z/qdrant-operator/internal/usecases"
)

func strandedStatus() domain.ClusterStatus {
	status := clusterPending()
	status.Conditions = domain.SetCondition(status.Conditions, domain.Condition{
		Type:    "ScaleDownUnsafe",
		Status:  domain.ConditionTrue,
		Reason:  "ShardsOnRemovedPeers",
		Message: "scale-down strands shard replicas: docs/2",
	})
	return status
}

func checkStranded(t *testing.T, qdrant *fakes.Qdrant, replicas int, current domain.ClusterStatus) domain.ClusterStatus {
	t.Helper()
	use := usecases.CheckStrandedShards{Qdrant: qdrant, Kubernetes: clusterKubernetes(), Clock: clusterClock}
	status, err := use.Execute(context.Background(), clusterSpec(t, replicas, nil), current)
	if err != nil {
		t.Fatal(err)
	}
	return status
}

func TestStrandedShardsKeepScaleDownUnsafeWhileAPeerBeyondTheCountHoldsOne(t *testing.T) {
	status := checkStranded(t, peeredQdrant(3), 2, strandedStatus())

	clusterAssertEqual(t, conditionsOf(status)["ScaleDownUnsafe"], conditionState{domain.ConditionTrue, "ShardsOnRemovedPeers"})
}

func TestStrandedShardsKeepScaleDownUnsafeWhenTheSurveyFails(t *testing.T) {
	qdrant := peeredQdrant(3)
	clear(qdrant.NodePeerIDs)

	status := checkStranded(t, qdrant, 3, strandedStatus())

	clusterAssertEqual(t, conditionsOf(status)["ScaleDownUnsafe"], conditionState{domain.ConditionTrue, "ShardsOnRemovedPeers"})
}

func TestStrandedShardsFallbackToAnotherNodeWhenPodZeroIsUnreachable(t *testing.T) {
	qdrant := peeredQdrant(3)
	qdrant.AddCollection(clusterPodURL(1), "docs", 0, nil)
	delete(qdrant.NodePeerIDs, clusterPodURL(0))

	status := checkStranded(t, qdrant, 2, strandedStatus())

	clusterAssertEqual(t, conditionsOf(status)["ScaleDownUnsafe"], conditionState{domain.ConditionTrue, "ShardsOnRemovedPeers"})

	cleared := checkStranded(t, qdrant, 3, strandedStatus())
	clusterAssertEqual(t, conditionsOf(cleared)["ScaleDownUnsafe"], conditionState{domain.ConditionFalse, "NoStrandedShards"})
}

func TestStrandedShardsClearScaleDownUnsafeOnceThePeerIsBackWithinTheCount(t *testing.T) {
	status := checkStranded(t, peeredQdrant(3), 3, strandedStatus())

	clusterAssertEqual(t, conditionsOf(status)["ScaleDownUnsafe"], conditionState{domain.ConditionFalse, "NoStrandedShards"})
}

func TestStrandedShardsLeaveAClusterWithoutTheConditionAlone(t *testing.T) {
	qdrant := peeredQdrant(3)
	delete(qdrant.NodePeerIDs, clusterPodURL(0))

	status := checkStranded(t, qdrant, 2, clusterPending())

	if _, ok := conditionsOf(status)["ScaleDownUnsafe"]; ok {
		t.Fatalf("want no ScaleDownUnsafe condition, got %v", status.Conditions)
	}
}
