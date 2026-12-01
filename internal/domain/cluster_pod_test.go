package domain_test

import (
	"reflect"
	"testing"

	"github.com/4thel00z/qdrant-operator/internal/domain"
)

func valuesDigest(t *testing.T, spec domain.ClusterSpec) string {
	t.Helper()
	digest, err := domain.ValuesDigest(domain.ChartVersion(spec.Version), spec.HelmValues())
	if err != nil {
		t.Fatal(err)
	}
	return digest
}

// The digests are those of operator 0.8.1: a new spec field must not change the values of a cluster
// that does not set it, or every existing cluster gets a Helm upgrade when the operator is upgraded.
func TestUnsetPodSettingsKeepTheValuesDigestOfExistingClusters(t *testing.T) {
	spec := domain.DefaultClusterSpec("demo", "search", "v1.20.2")
	if got := valuesDigest(t, spec); got != "7794010dee1355b7952c2e40245e842ba1e2a909da4aaac30e3dc214da01c0f2" {
		t.Errorf("default spec digest %s", got)
	}
	spec.Replicas = 3
	spec.TLS = domain.TLSSpec{Enabled: true, SecretName: "tls", CAKey: "ca.crt"}
	if got := valuesDigest(t, spec); got != "3831a8c84f315c4709b53d6b6cb49121588bb974846d1b5d398d37740af03eb1" {
		t.Errorf("TLS spec digest %s", got)
	}
}

func TestPodSettingsReachTheChartValues(t *testing.T) {
	spec := domain.DefaultClusterSpec("demo", "search", "v1.20.2")
	spec.Image.PullSecrets = []string{"registry"}
	spec.Image.Unprivileged = true
	spec.Pod = domain.PodSettingsSpec{
		Env:                       []domain.JSON{{"name": "QDRANT__LOG_LEVEL", "value": "DEBUG"}},
		PriorityClassName:         "search-critical",
		ServiceAccountAnnotations: map[string]string{"eks.amazonaws.com/role-arn": "arn:aws:iam::1:role/qdrant"},
		PodSecurityContext:        domain.JSON{"seccompProfile": domain.JSON{"type": "RuntimeDefault"}},
		ContainerSecurityContext:  domain.JSON{"capabilities": domain.JSON{"drop": []any{"ALL"}}},
		SidecarContainers:         []domain.JSON{{"name": "proxy", "image": "envoy"}},
	}

	values := spec.HelmValues()

	want := domain.JSON{
		"env":                      []any{domain.JSON{"name": "QDRANT__LOG_LEVEL", "value": "DEBUG"}},
		"priorityClassName":        "search-critical",
		"serviceAccount":           domain.JSON{"annotations": domain.JSON{"eks.amazonaws.com/role-arn": "arn:aws:iam::1:role/qdrant"}},
		"podSecurityContext":       domain.JSON{"seccompProfile": domain.JSON{"type": "RuntimeDefault"}},
		"containerSecurityContext": domain.JSON{"capabilities": domain.JSON{"drop": []any{"ALL"}}},
		"sidecarContainers":        []any{domain.JSON{"name": "proxy", "image": "envoy"}},
		"imagePullSecrets":         []any{domain.JSON{"name": "registry"}},
	}
	for key, value := range want {
		if !reflect.DeepEqual(values[key], value) {
			t.Errorf("%s: %v", key, values[key])
		}
	}
	if image := values["image"].(domain.JSON); image["useUnprivilegedImage"] != true {
		t.Errorf("image %v", image)
	}
}

func TestUnsetPodSettingsLeaveTheChartDefaults(t *testing.T) {
	values := domain.DefaultClusterSpec("demo", "search", "v1.20.2").HelmValues()
	for _, key := range []string{"env", "priorityClassName", "serviceAccount", "podSecurityContext", "containerSecurityContext", "sidecarContainers", "imagePullSecrets", "additionalVolumes", "additionalVolumeMounts"} {
		if _, ok := values[key]; ok {
			t.Errorf("%s set to %v", key, values[key])
		}
	}
	if _, ok := values["image"].(domain.JSON)["useUnprivilegedImage"]; ok {
		t.Error("useUnprivilegedImage set")
	}
}

func TestAdditionalVolumesFollowTheTLSVolume(t *testing.T) {
	spec := domain.DefaultClusterSpec("demo", "search", "v1.20.2")
	spec.TLS = domain.TLSSpec{Enabled: true, SecretName: "tls", CAKey: "ca.crt"}
	spec.Pod.AdditionalVolumes = []domain.JSON{{"name": "cache", "emptyDir": domain.JSON{}}}
	spec.Pod.AdditionalVolumeMounts = []domain.JSON{{"name": "cache", "mountPath": "/cache"}}

	values := spec.HelmValues()

	volumes := values["additionalVolumes"].([]any)
	mounts := values["additionalVolumeMounts"].([]any)
	if len(volumes) != 2 || volumes[0].(domain.JSON)["name"] != "tls" || volumes[1].(domain.JSON)["name"] != "cache" {
		t.Errorf("volumes %v", volumes)
	}
	if len(mounts) != 2 || mounts[0].(domain.JSON)["name"] != "tls" || mounts[1].(domain.JSON)["mountPath"] != "/cache" {
		t.Errorf("mounts %v", mounts)
	}
}
