package controller_test

import (
	"context"
	"fmt"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	eventsv1 "k8s.io/api/events/v1"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"

	"github.com/4thel00z/qdrant-operator/internal/domain"
	"github.com/4thel00z/qdrant-operator/internal/fakes"
	"github.com/4thel00z/qdrant-operator/internal/usecases"
)

func releasedReplicas(w *world) any {
	release, _ := w.Helm.Release("qdrant-db", w.Namespace)
	return release.Values["replicaCount"]
}

func warned(t *testing.T, w *world, reason string) (bool, string) {
	t.Helper()
	recorded := &eventsv1.EventList{}
	if err := w.Direct.List(context.Background(), recorded, client.InNamespace(w.Namespace)); err != nil {
		return false, err.Error()
	}
	for _, event := range recorded.Items {
		if event.Regarding.Name == "db" && event.Reason == reason && event.Type == corev1.EventTypeWarning {
			return true, ""
		}
	}
	return false, fmt.Sprintf("events %+v", recorded.Items)
}

func TestClusterControllerHoldsBackAStrandingScaleDownUntilTheAnnotationAllowsIt(t *testing.T) {
	ctx := context.Background()
	qdrant := &peerQdrant{Qdrant: fakes.NewQdrant()}
	w := startWorld(t, func(w *world) { evenShards(w, qdrant.Qdrant) }, registerPeerClusters(qdrant))
	settledStatefulSet(t, w)
	create(t, w, clusterObject("db", clusterSpec(peerPods)))
	awaitRunning(t, w)

	object := clusterFetch(t, w, "db")
	object.Spec.Replicas = ptr.To(int32(peerPods - 1))
	if err := w.Direct.Update(ctx, object); err != nil {
		t.Fatal(err)
	}
	eventually(t, func() (bool, string) {
		condition, _ := statusCondition(clusterFetch(t, w, "db"), "Progressing")
		return condition.Reason == usecases.ScaleDownBlocked, fmt.Sprintf("progressing %+v", condition)
	})
	eventually(t, func() (bool, string) { return warned(t, w, usecases.ScaleDownBlocked) })
	consistently(t, 2*time.Second, func() (bool, string) {
		replicas := releasedReplicas(w)
		return replicas == peerPods, fmt.Sprintf("released replicas %v", replicas)
	})

	object = clusterFetch(t, w, "db")
	patch := client.MergeFrom(object.DeepCopy())
	object.Annotations = map[string]string{domain.AllowUnsafeScaleDownAnnotation: "true"}
	if err := w.Direct.Patch(ctx, object, patch); err != nil {
		t.Fatal(err)
	}
	eventually(t, func() (bool, string) {
		replicas := releasedReplicas(w)
		return replicas == peerPods-1, fmt.Sprintf("released replicas %v", replicas)
	})
}
