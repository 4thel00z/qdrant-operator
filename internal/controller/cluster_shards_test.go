package controller_test

import (
	"fmt"
	"testing"

	qdrantv1alpha1 "github.com/4thel00z/qdrant-operator/api/v1alpha1"
	"github.com/4thel00z/qdrant-operator/internal/fakes"
)

func awaitShardsAvailable(t *testing.T, w *world, status qdrantv1alpha1.ConditionStatus, reason string) {
	t.Helper()
	eventually(t, func() (bool, string) {
		object := clusterFetch(t, w, "db")
		condition, found := statusCondition(object, "ShardsAvailable")
		return found && condition.Status == status && condition.Reason == reason, fmt.Sprintf("conditions %+v", object.Status.Conditions)
	})
}

func TestClusterControllerReportsAShardWhosePodStopsAnswering(t *testing.T) {
	qdrant := &peerQdrant{Qdrant: fakes.NewQdrant()}
	w := startWorld(t, func(w *world) { evenShards(w, qdrant.Qdrant) }, registerPeerClusters(qdrant))
	settledStatefulSet(t, w)
	create(t, w, clusterObject("db", clusterSpec(peerPods)))
	awaitShardsAvailable(t, w, qdrantv1alpha1.ConditionTrue, "AllShardsAvailable")

	qdrant.silence(nodeURL(peerPods-1, "db", w.Namespace))

	awaitShardsAvailable(t, w, qdrantv1alpha1.ConditionFalse, "ShardsUnavailable")
	condition, _ := statusCondition(clusterFetch(t, w, "db"), "ShardsAvailable")
	if condition.Message != "no Active replica on a running pod: docs/2" {
		t.Errorf("message %q", condition.Message)
	}
}
