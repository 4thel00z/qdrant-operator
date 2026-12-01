package usecases_test

import (
	"context"
	"errors"
	"strings"
	"testing"

	"github.com/4thel00z/qdrant-operator/internal/domain"
	"github.com/4thel00z/qdrant-operator/internal/fakes"
	"github.com/4thel00z/qdrant-operator/internal/usecases"
)

func blockedSkip(t *testing.T, use usecases.ReconcileCluster, spec domain.ClusterSpec, generation int64, current domain.ClusterStatus) *usecases.VersionSkipError {
	t.Helper()
	_, err := use.Execute(context.Background(), spec, generation, current)
	var skip *usecases.VersionSkipError
	if !errors.As(err, &skip) {
		t.Fatalf("want VersionSkipError, got %v", err)
	}
	return skip
}

func TestReconcileHoldsBackAVersionChangeThatSkipsMinorVersions(t *testing.T) {
	helm := fakes.NewCountingHelm()
	use := clusterReconciler(helm, clusterKubernetes(), fakes.NewQdrant())
	applied := reconcileOK(t, use, clusterSpec(t, 2, domain.JSON{"version": "v1.16.3"}), 1, clusterPending())
	applied.Phase = domain.PhaseRunning

	skip := blockedSkip(t, use, clusterSpec(t, 2, domain.JSON{"version": "v1.20.2"}), 2, applied)

	clusterAssertEqual(t, helm.ApplyCalls(), 1)
	clusterAssertEqual(t, skip.Status.Phase, domain.PhaseRunning)
	clusterAssertEqual(t, skip.Status.Version, "v1.16.3")
	clusterAssertEqual(t, skip.Status.ObservedGeneration, int64(2))
	clusterAssertEqual(t, conditionsOf(skip.Status)["Progressing"], conditionState{domain.ConditionFalse, usecases.VersionSkipBlocked})
	if !usecases.IsVersionSkipBlocked(skip.Status.Conditions) {
		t.Error("blocked condition not recognised")
	}
	if message := conditionMessage(skip.Status, "Progressing"); !strings.Contains(message, "next: 1.17") || !strings.Contains(message, domain.AllowVersionSkipAnnotation) {
		t.Errorf("message %q", message)
	}
}

func TestReconcileAppliesASkippingVersionChangeWhenAllowed(t *testing.T) {
	helm := fakes.NewCountingHelm()
	use := clusterReconciler(helm, clusterKubernetes(), fakes.NewQdrant())
	applied := reconcileOK(t, use, clusterSpec(t, 2, domain.JSON{"version": "v1.16.3"}), 1, clusterPending())
	target := clusterSpec(t, 2, domain.JSON{"version": "v1.20.2"})
	skip := blockedSkip(t, use, target, 2, applied)
	target.AllowVersionSkip = true

	upgraded := reconcileOK(t, use, target, 2, skip.Status)

	release, _ := helm.Release(clusterRelease, clusterNS)
	clusterAssertEqual(t, release.ChartVersion, "1.20.2")
	clusterAssertEqual(t, upgraded.Version, "v1.20.2")
	clusterAssertEqual(t, conditionsOf(upgraded)["Progressing"].Reason, "HelmReleaseApplied")
}

func TestReconcileClearsTheBlockWhenTheVersionIsReverted(t *testing.T) {
	helm := fakes.NewCountingHelm()
	use := clusterReconciler(helm, clusterKubernetes(), fakes.NewQdrant())
	original := clusterSpec(t, 2, domain.JSON{"version": "v1.16.3"})
	applied := reconcileOK(t, use, original, 1, clusterPending())
	skip := blockedSkip(t, use, clusterSpec(t, 2, domain.JSON{"version": "v1.20.2"}), 2, applied)

	reverted := reconcileOK(t, use, original, 3, skip.Status)

	clusterAssertEqual(t, conditionsOf(reverted)["Progressing"].Reason, "HelmReleaseApplied")
	clusterAssertEqual(t, reverted.ObservedGeneration, int64(3))
}

func TestReconcileStepsOneMinorVersion(t *testing.T) {
	helm := fakes.NewCountingHelm()
	use := clusterReconciler(helm, clusterKubernetes(), fakes.NewQdrant())
	applied := reconcileOK(t, use, clusterSpec(t, 2, domain.JSON{"version": "v1.16.3"}), 1, clusterPending())

	stepped := reconcileOK(t, use, clusterSpec(t, 2, domain.JSON{"version": "v1.17.1"}), 2, applied)

	clusterAssertEqual(t, stepped.Version, "v1.17.1")
	clusterAssertEqual(t, helm.ApplyCalls(), 2)
}

func TestObserveKeepsAVersionSkipBlockedOnAReadyCluster(t *testing.T) {
	ctx := context.Background()
	kubernetes := clusterKubernetes()
	use := clusterReconciler(fakes.NewCountingHelm(), kubernetes, fakes.NewQdrant())
	observe := usecases.ObserveCluster{Kubernetes: kubernetes, Clock: clusterClock}
	applied := reconcileOK(t, use, clusterSpec(t, 2, domain.JSON{"version": "v1.16.3"}), 1, clusterPending())
	kubernetes.StatefulSets[clusterStsKey] = domain.StatefulSetStatus{Replicas: 2, ReadyReplicas: 2}
	target := clusterSpec(t, 2, domain.JSON{"version": "v1.20.2"})
	skip := blockedSkip(t, use, target, 2, applied)

	observed, err := observe.Execute(ctx, target, skip.Status)
	clusterOK(t, err)

	clusterAssertEqual(t, conditionsOf(observed)["Progressing"], conditionState{domain.ConditionFalse, usecases.VersionSkipBlocked})
	clusterAssertEqual(t, observed.Phase, domain.PhaseRunning)

	target.AllowVersionSkip = true
	allowed, err := observe.Execute(ctx, target, skip.Status)
	clusterOK(t, err)
	clusterAssertEqual(t, conditionsOf(allowed)["Progressing"].Reason, "RolloutComplete")
}
