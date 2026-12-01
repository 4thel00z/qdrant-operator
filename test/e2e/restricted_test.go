//go:build e2e

package e2e_test

import (
	"context"
	"encoding/json"
	"slices"
	"strings"
	"testing"
	"time"

	"k8s.io/apimachinery/pkg/types"
)

const (
	restrictedNamespace = "qdrant-e2e-restricted"
	restrictedCluster   = "locked"
	restrictedMarker    = "e2e.qdrant.io/marker"
)

type podEnv struct {
	Name  string `json:"name"`
	Value string `json:"value"`
}

type podMount struct {
	Name      string `json:"name"`
	MountPath string `json:"mountPath"`
}

type podContainer struct {
	Name         string     `json:"name"`
	Image        string     `json:"image"`
	Env          []podEnv   `json:"env"`
	VolumeMounts []podMount `json:"volumeMounts"`
}

type restrictedPod struct {
	Spec struct {
		ServiceAccountName string         `json:"serviceAccountName"`
		InitContainers     []podContainer `json:"initContainers"`
		Containers         []podContainer `json:"containers"`
	} `json:"spec"`
}

// A namespace that enforces the restricted Pod Security Standard admits the Qdrant pods only with
// the unprivileged image (no root init container) and the seccomp and capability settings.
func TestClusterRunsUnderTheRestrictedPodSecurityStandard(t *testing.T) {
	scenario(t)
	kubectl(t, "create", "namespace", restrictedNamespace)
	t.Cleanup(func() {
		kubectlRun("delete", clusters.plural, "--all", "-n", restrictedNamespace, "--timeout=120s")
		kubectlRun("delete", "namespace", restrictedNamespace, "--timeout=180s")
	})
	kubectl(t, "label", "namespace", restrictedNamespace,
		"pod-security.kubernetes.io/enforce=restricted", "pod-security.kubernetes.io/enforce-version=latest")
	cluster := toUnstructured(customResource(clusters, restrictedCluster, object{
		"version":     qdrantVersion,
		"replicas":    int64(1),
		"resources":   object{"requests": object{"cpu": "100m", "memory": "256Mi"}},
		"persistence": object{"size": "1Gi"},
		"image":       object{"unprivileged": true},
		"podSecurityContext": object{
			"runAsNonRoot":   true,
			"seccompProfile": object{"type": "RuntimeDefault"},
		},
		"containerSecurityContext": object{
			"capabilities":   object{"drop": []any{"ALL"}},
			"seccompProfile": object{"type": "RuntimeDefault"},
		},
		"env":                    []any{object{"name": "QDRANT__LOG_LEVEL", "value": "DEBUG"}},
		"serviceAccount":         object{"annotations": object{restrictedMarker: "restricted"}},
		"additionalVolumes":      []any{object{"name": "scratch", "emptyDir": object{}}},
		"additionalVolumeMounts": []any{object{"name": "scratch", "mountPath": "/scratch"}},
	}))
	cluster.SetNamespace(restrictedNamespace)
	if err := kube.Create(context.Background(), cluster); err != nil {
		t.Fatalf("create cluster: %v", err)
	}

	waitForRestrictedRunning(t)

	release := "qdrant-" + restrictedCluster
	pod := restrictedPod{}
	if err := json.Unmarshal([]byte(kubectl(t, "get", "pod", release+"-0", "-n", restrictedNamespace, "-o", "json")), &pod); err != nil {
		t.Fatal(err)
	}
	if len(pod.Spec.InitContainers) != 0 {
		t.Errorf("init containers %+v", pod.Spec.InitContainers)
	}
	index := slices.IndexFunc(pod.Spec.Containers, func(container podContainer) bool {
		return container.Name == "qdrant"
	})
	if index < 0 {
		t.Fatalf("no qdrant container in %+v", pod.Spec.Containers)
	}
	qdrantContainer := pod.Spec.Containers[index]
	if !strings.HasSuffix(qdrantContainer.Image, "-unprivileged") {
		t.Errorf("image %s", qdrantContainer.Image)
	}
	if !strings.Contains(envPairs(qdrantContainer.Env), "QDRANT__LOG_LEVEL=DEBUG") {
		t.Errorf("env %+v", qdrantContainer.Env)
	}
	if !slices.ContainsFunc(qdrantContainer.VolumeMounts, func(mount podMount) bool {
		return mount.Name == "scratch" && mount.MountPath == "/scratch"
	}) {
		t.Errorf("mounts %+v", qdrantContainer.VolumeMounts)
	}
	annotation := kubectl(t, "get", "serviceaccount", pod.Spec.ServiceAccountName, "-n", restrictedNamespace,
		"-o", "jsonpath={.metadata.annotations.e2e\\.qdrant\\.io/marker}")
	if annotation != "restricted" {
		t.Errorf("service account %s annotation %q", pod.Spec.ServiceAccountName, annotation)
	}
}

func envPairs(env []podEnv) string {
	pairs := make([]string, 0, len(env))
	for _, variable := range env {
		pairs = append(pairs, variable.Name+"="+variable.Value)
	}
	return strings.Join(pairs, " ")
}

func waitForRestrictedRunning(t *testing.T) {
	t.Helper()
	deadline := time.Now().Add(timeout)
	status := map[string]any{}
	for time.Now().Before(deadline) {
		found := toUnstructured(object{"apiVersion": apiVersion, "kind": clusters.kind})
		if err := kube.Get(context.Background(), types.NamespacedName{Namespace: restrictedNamespace, Name: restrictedCluster}, found); err != nil {
			t.Fatal(err)
		}
		status = statusOf(found)
		if status["phase"] == "Running" {
			return
		}
		time.Sleep(pollInterval)
	}
	events, _ := kubectlRun("get", "events", "-n", restrictedNamespace, "--sort-by=.lastTimestamp")
	t.Fatalf("cluster %s never reached Running; last status %v\nevents:\n%s", restrictedCluster, status, events)
}
