package translate_test

import (
	"encoding/json"
	"reflect"
	"testing"

	qdrantv1alpha1 "github.com/4thel00z/qdrant-operator/api/v1alpha1"
	"github.com/4thel00z/qdrant-operator/internal/domain"
	"github.com/4thel00z/qdrant-operator/internal/translate"
)

func TestPodSettingsTranslateIntoChartValues(t *testing.T) {
	raw := json.RawMessage(`{
		"version": "v1.20.2",
		"image": {"pullSecrets": [{"name": "registry"}], "unprivileged": true},
		"env": [
			{"name": "QDRANT__LOG_LEVEL", "value": "DEBUG"},
			{"name": "QDRANT__STORAGE__SNAPSHOTS_CONFIG__S3_CONFIG__ACCESS_KEY", "valueFrom": {"secretKeyRef": {"name": "s3", "key": "access"}}}
		],
		"priorityClassName": "search-critical",
		"serviceAccount": {"annotations": {"iam.gke.io/gcp-service-account": "qdrant@project.iam.gserviceaccount.com"}},
		"podSecurityContext": {"seccompProfile": {"type": "RuntimeDefault"}},
		"containerSecurityContext": {"capabilities": {"drop": ["ALL"]}},
		"sidecarContainers": [{"name": "proxy", "image": "envoyproxy/envoy:v1.32.0", "ports": [{"containerPort": 8443}]}],
		"additionalVolumes": [{"name": "cache", "emptyDir": {"sizeLimit": "1Gi"}}],
		"additionalVolumeMounts": [{"name": "cache", "mountPath": "/cache"}]
	}`)
	spec := qdrantv1alpha1.QdrantClusterSpec{}
	decodeStrict(t, raw, &spec)

	cluster, err := translate.ClusterSpecFromAPI("demo", "search", spec)
	if err != nil {
		t.Fatal(err)
	}
	values := cluster.HelmValues()

	want := map[string]any{
		"env": []any{
			domain.JSON{"name": "QDRANT__LOG_LEVEL", "value": "DEBUG"},
			domain.JSON{"name": "QDRANT__STORAGE__SNAPSHOTS_CONFIG__S3_CONFIG__ACCESS_KEY", "valueFrom": map[string]any{"secretKeyRef": map[string]any{"name": "s3", "key": "access"}}},
		},
		"priorityClassName":        "search-critical",
		"serviceAccount":           domain.JSON{"annotations": domain.JSON{"iam.gke.io/gcp-service-account": "qdrant@project.iam.gserviceaccount.com"}},
		"podSecurityContext":       domain.JSON{"seccompProfile": map[string]any{"type": "RuntimeDefault"}},
		"containerSecurityContext": domain.JSON{"capabilities": map[string]any{"drop": []any{"ALL"}}},
		"sidecarContainers":        []any{domain.JSON{"name": "proxy", "image": "envoyproxy/envoy:v1.32.0", "ports": []any{map[string]any{"containerPort": float64(8443)}}}},
		"additionalVolumes":        []any{domain.JSON{"name": "cache", "emptyDir": map[string]any{"sizeLimit": "1Gi"}}},
		"additionalVolumeMounts":   []any{domain.JSON{"name": "cache", "mountPath": "/cache"}},
		"imagePullSecrets":         []any{domain.JSON{"name": "registry"}},
	}
	for key, value := range want {
		if !reflect.DeepEqual(values[key], value) {
			t.Errorf("%s:\n got %#v\nwant %#v", key, values[key], value)
		}
	}
	if values["image"].(domain.JSON)["useUnprivilegedImage"] != true {
		t.Errorf("image %v", values["image"])
	}
}
