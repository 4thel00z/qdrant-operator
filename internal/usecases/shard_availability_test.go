package usecases_test

import (
	"context"
	"strings"
	"testing"

	"github.com/4thel00z/qdrant-operator/internal/domain"
	"github.com/4thel00z/qdrant-operator/internal/fakes"
	"github.com/4thel00z/qdrant-operator/internal/usecases"
)

func checkAvailability(t *testing.T, qdrant *fakes.Qdrant, spec domain.ClusterSpec) domain.ClusterStatus {
	t.Helper()
	use := usecases.CheckShardAvailability{Qdrant: qdrant, Kubernetes: clusterKubernetes(), Clock: clusterClock}
	status, err := use.Execute(context.Background(), spec, clusterPending())
	if err != nil {
		t.Fatal(err)
	}
	return status
}

func TestShardsAreAvailableWhenEachHasAnActiveReplicaOnAnAnsweringPod(t *testing.T) {
	status := checkAvailability(t, peeredQdrant(3), clusterSpec(t, 3, nil))

	clusterAssertEqual(t, conditionsOf(status)["ShardsAvailable"], conditionState{domain.ConditionTrue, "AllShardsAvailable"})
}

func TestAShardOnAPodThatDoesNotAnswerIsUnavailable(t *testing.T) {
	qdrant := peeredQdrant(3)
	delete(qdrant.NodePeerIDs, clusterPodURL(2))

	status := checkAvailability(t, qdrant, clusterSpec(t, 3, nil))

	clusterAssertEqual(t, conditionsOf(status)["ShardsAvailable"], conditionState{domain.ConditionFalse, "ShardsUnavailable"})
	if !strings.Contains(conditionMessage(status, "ShardsAvailable"), "docs/2") {
		t.Errorf("message %q", conditionMessage(status, "ShardsAvailable"))
	}
}

func TestAShardOnAPeerBeyondTheReplicaCountIsUnavailable(t *testing.T) {
	status := checkAvailability(t, peeredQdrant(3), clusterSpec(t, 2, nil))

	clusterAssertEqual(t, conditionsOf(status)["ShardsAvailable"], conditionState{domain.ConditionFalse, "ShardsUnavailable"})
	if !strings.Contains(conditionMessage(status, "ShardsAvailable"), "docs/2") {
		t.Errorf("message %q", conditionMessage(status, "ShardsAvailable"))
	}
}

func TestShardAvailabilityIsLeftAloneWhenNoPodAnswers(t *testing.T) {
	qdrant := peeredQdrant(3)
	for ordinal := range 3 {
		delete(qdrant.NodePeerIDs, clusterPodURL(ordinal))
	}

	status := checkAvailability(t, qdrant, clusterSpec(t, 3, nil))

	if _, ok := conditionsOf(status)["ShardsAvailable"]; ok {
		t.Fatalf("want no ShardsAvailable condition, got %v", status.Conditions)
	}
}

func TestShardAvailabilityIsNotCheckedOnAStandaloneNode(t *testing.T) {
	status := checkAvailability(t, peeredQdrant(1), clusterSpec(t, 1, domain.JSON{"cluster": domain.JSON{"enabled": false}}))

	if _, ok := conditionsOf(status)["ShardsAvailable"]; ok {
		t.Fatalf("want no ShardsAvailable condition, got %v", status.Conditions)
	}
}
