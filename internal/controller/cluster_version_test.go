package controller_test

import (
	"context"
	"fmt"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	eventsv1 "k8s.io/api/events/v1"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"

	"github.com/4thel00z/qdrant-operator/internal/controller"
	"github.com/4thel00z/qdrant-operator/internal/domain"
	"github.com/4thel00z/qdrant-operator/internal/usecases"
)

// registerSlowClusters never requeues within a test, so only watch events start a reconcile.
func registerSlowClusters(helm *clusterHelm) Register {
	return func(manager ctrl.Manager, deps controller.Dependencies) error {
		deps.Helm = helm
		deps.Timing.ClusterObserve = time.Hour
		deps.Timing.ClusterPendingObserve = time.Hour
		return (&controller.ClusterReconciler{Dependencies: deps}).SetupWithManager(manager, 2)
	}
}

func chartVersion(helm *clusterHelm, namespace string) string {
	release, _ := helm.Release("qdrant-db", namespace)
	return release.ChartVersion
}

func TestClusterControllerHoldsBackAVersionSkipUntilTheAnnotationAllowsIt(t *testing.T) {
	ctx := context.Background()
	helm := newClusterHelm(false)
	w := startWorld(t, nil, registerSlowClusters(helm))
	create(t, w, clusterObject("db", clusterSpec(1)))
	eventually(t, func() (bool, string) {
		version := chartVersion(helm, w.Namespace)
		return version == "1.16.3", fmt.Sprintf("chart %q", version)
	})

	object := clusterFetch(t, w, "db")
	object.Spec.Version = "v1.20.2"
	if err := w.Direct.Update(ctx, object); err != nil {
		t.Fatal(err)
	}
	eventually(t, func() (bool, string) {
		condition, _ := statusCondition(clusterFetch(t, w, "db"), "Progressing")
		return condition.Reason == usecases.VersionSkipBlocked, fmt.Sprintf("progressing %+v", condition)
	})
	consistently(t, time.Second, func() (bool, string) {
		version := chartVersion(helm, w.Namespace)
		return version == "1.16.3", fmt.Sprintf("chart %q", version)
	})

	object = clusterFetch(t, w, "db")
	patch := client.MergeFrom(object.DeepCopy())
	object.Annotations = map[string]string{domain.AllowVersionSkipAnnotation: "true"}
	if err := w.Direct.Patch(ctx, object, patch); err != nil {
		t.Fatal(err)
	}
	eventually(t, func() (bool, string) {
		version := chartVersion(helm, w.Namespace)
		current := clusterFetch(t, w, "db").Status
		return version == "1.20.2" && current.Version == "v1.20.2", fmt.Sprintf("chart %q, status version %q", version, current.Version)
	})
}

func TestClusterControllerRecordsAWarningForAVersionSkip(t *testing.T) {
	ctx := context.Background()
	helm := newClusterHelm(false)
	w := startWorld(t, nil, registerSlowClusters(helm))
	create(t, w, clusterObject("db", clusterSpec(1)))
	eventually(t, func() (bool, string) {
		return chartVersion(helm, w.Namespace) == "1.16.3", "release missing"
	})

	object := clusterFetch(t, w, "db")
	object.Spec.Version = "v1.18.0"
	if err := w.Direct.Update(ctx, object); err != nil {
		t.Fatal(err)
	}

	eventually(t, func() (bool, string) {
		recorded := &eventsv1.EventList{}
		if err := w.Direct.List(ctx, recorded, client.InNamespace(w.Namespace)); err != nil {
			return false, err.Error()
		}
		for _, event := range recorded.Items {
			if event.Regarding.Name == "db" && event.Reason == usecases.VersionSkipBlocked && event.Type == corev1.EventTypeWarning {
				return true, ""
			}
		}
		return false, fmt.Sprintf("events %+v", recorded.Items)
	})
}

// On a real cluster the periodic observe replaces the blocked Progressing condition once the StatefulSet
// is ready; envtest has no StatefulSet controller, so the test replaces it the same way.
func TestClusterControllerAppliesAnAllowedSkipAfterObserveReplacedTheCondition(t *testing.T) {
	ctx := context.Background()
	helm := newClusterHelm(false)
	w := startWorld(t, nil, registerSlowClusters(helm))
	create(t, w, clusterObject("db", clusterSpec(1)))
	eventually(t, func() (bool, string) {
		return chartVersion(helm, w.Namespace) == "1.16.3", "first apply missing"
	})

	object := clusterFetch(t, w, "db")
	object.Spec.Version = "v1.20.2"
	if err := w.Direct.Update(ctx, object); err != nil {
		t.Fatal(err)
	}
	eventually(t, func() (bool, string) {
		condition, _ := statusCondition(clusterFetch(t, w, "db"), "Progressing")
		return condition.Reason == usecases.VersionSkipBlocked, fmt.Sprintf("progressing %+v", condition)
	})
	object = clusterFetch(t, w, "db")
	for index, condition := range object.Status.Conditions {
		if condition.Type != "Progressing" {
			continue
		}
		object.Status.Conditions[index].Reason = "RolloutComplete"
		object.Status.Conditions[index].Message = "StatefulSet rollout complete"
	}
	if err := w.Direct.Status().Update(ctx, object); err != nil {
		t.Fatal(err)
	}

	object = clusterFetch(t, w, "db")
	patch := client.MergeFrom(object.DeepCopy())
	object.Annotations = map[string]string{domain.AllowVersionSkipAnnotation: "true"}
	if err := w.Direct.Patch(ctx, object, patch); err != nil {
		t.Fatal(err)
	}
	eventually(t, func() (bool, string) {
		version := chartVersion(helm, w.Namespace)
		return version == "1.20.2", fmt.Sprintf("chart %q", version)
	})
}
