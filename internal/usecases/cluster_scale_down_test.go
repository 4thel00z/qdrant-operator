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

func scaledDownKubernetes(from int) *fakes.Kubernetes {
	kubernetes := clusterKubernetes()
	kubernetes.StatefulSets[clusterStsKey] = domain.StatefulSetStatus{Replicas: from, ReadyReplicas: from}
	kubernetes.VolumeClaims[clusterNS] = claimSet(from)
	return kubernetes
}

func runningStatus(generation int64) domain.ClusterStatus {
	return domain.ClusterStatus{Phase: domain.PhaseRunning, ObservedGeneration: generation}
}

func TestScaleDownThatStrandsShardsIsBlockedBeforeHelmRuns(t *testing.T) {
	helm := fakes.NewCountingHelm()
	use := clusterReconciler(helm, scaledDownKubernetes(3), peeredQdrant(3))

	_, err := use.Execute(context.Background(), clusterSpec(t, 2, nil), 2, runningStatus(1))

	var blocked *usecases.ScaleDownBlockedError
	if !errors.As(err, &blocked) {
		t.Fatalf("want ScaleDownBlockedError, got %v", err)
	}
	clusterAssertEqual(t, helm.ApplyCalls(), 0)
	clusterAssertEqual(t, blocked.Status.Phase, domain.PhaseRunning)
	clusterAssertEqual(t, blocked.Status.ObservedGeneration, int64(1))
	clusterAssertEqual(t, conditionsOf(blocked.Status)["Progressing"], conditionState{domain.ConditionFalse, usecases.ScaleDownBlocked})
	for _, want := range []string{"docs/2", domain.AllowUnsafeScaleDownAnnotation, "drainOnScaleDown"} {
		if !strings.Contains(blocked.Message, want) {
			t.Errorf("message %q lacks %q", blocked.Message, want)
		}
	}
}

func TestScaleDownWithTheAnnotationAppliesAndFlagsStrandedShards(t *testing.T) {
	helm := fakes.NewCountingHelm()
	kubernetes := scaledDownKubernetes(3)
	qdrant := peeredQdrant(3)
	spec := clusterSpec(t, 2, nil)
	spec.AllowUnsafeScaleDown = true

	status := reconcileOK(t, clusterReconciler(helm, kubernetes, qdrant), spec, 2, clusterPending())

	clusterAssertEqual(t, helm.ApplyCalls(), 1)
	clusterAssertEqual(t, kubernetes.VolumeClaims[clusterNS], claimSet(3))
	clusterAssertEqual(t, len(qdrant.ShardOperations), 0)
	clusterAssertEqual(t, conditionsOf(status)["ScaleDownUnsafe"], conditionState{domain.ConditionTrue, "ShardsOnRemovedPeers"})
	if !strings.Contains(conditionMessage(status, "ScaleDownUnsafe"), "docs/2") {
		t.Errorf("message %q", conditionMessage(status, "ScaleDownUnsafe"))
	}
}

func TestScaleDownWhoseShardsHaveAnotherReplicaIsApplied(t *testing.T) {
	helm := fakes.NewCountingHelm()
	qdrant := peeredQdrant(3)
	qdrant.Replicas["docs"] = append(qdrant.Replicas["docs"], domain.Replica{ShardID: 2, PeerID: 100, State: domain.ShardActive})

	status := reconcileOK(t, clusterReconciler(helm, scaledDownKubernetes(3), qdrant), clusterSpec(t, 2, nil), 2, runningStatus(1))

	clusterAssertEqual(t, helm.ApplyCalls(), 1)
	clusterAssertEqual(t, status.ObservedGeneration, int64(2))
	if _, ok := conditionsOf(status)["ScaleDownUnsafe"]; ok {
		t.Errorf("want no ScaleDownUnsafe condition, got %v", status.Conditions)
	}
}
