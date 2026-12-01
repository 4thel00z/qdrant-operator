package controller_test

import (
	"context"
	"fmt"
	"testing"

	"github.com/prometheus/client_golang/prometheus/testutil"
	corev1 "k8s.io/api/core/v1"
	eventsv1 "k8s.io/api/events/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"

	qdrantv1alpha1 "github.com/4thel00z/qdrant-operator/api/v1alpha1"
	"github.com/4thel00z/qdrant-operator/internal/controller"
	"github.com/4thel00z/qdrant-operator/internal/domain"
)

func waitingEvent(t *testing.T, w *world, name string) (string, bool) {
	t.Helper()
	recorded := &eventsv1.EventList{}
	if err := w.Direct.List(context.Background(), recorded, client.InNamespace(w.Namespace)); err != nil {
		t.Fatal(err)
	}
	for _, event := range recorded.Items {
		if event.Regarding.Name == name && event.Reason == controller.WaitingReason && event.Type == corev1.EventTypeWarning {
			return event.Note, true
		}
	}
	return "", false
}

func TestACollectionWaitingForAMissingClusterIsExportedUntilItGoesAway(t *testing.T) {
	w := startWorld(t, nil, registerCollections)
	create(t, w, collectionObject("orphan", "no-such-cluster", "Retain"))
	waiting := func() int {
		return testutil.CollectAndCount(w.Deps.Metrics.ResourceWaiting)
	}

	eventually(t, func() (bool, string) {
		value := testutil.ToFloat64(w.Deps.Metrics.ResourceWaiting.WithLabelValues(domain.Collections.Kind, w.Namespace, "orphan"))
		return value == 1, fmt.Sprintf("waiting %v", value)
	})
	eventually(t, func() (bool, string) {
		note, found := waitingEvent(t, w, "orphan")
		return found, fmt.Sprintf("event %q", note)
	})

	object := fetch(t, w, "orphan", &qdrantv1alpha1.QdrantCollection{})
	if err := w.Direct.Delete(context.Background(), object); err != nil {
		t.Fatal(err)
	}
	eventually(t, func() (bool, string) {
		return waiting() == 0, fmt.Sprintf("waiting series %d", waiting())
	})
}
