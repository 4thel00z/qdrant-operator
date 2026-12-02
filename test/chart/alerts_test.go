package chart_test

import (
	"regexp"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/prometheus/client_golang/prometheus"

	"github.com/4thel00z/qdrant-operator/internal/controller"
	"github.com/4thel00z/qdrant-operator/internal/domain"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
)

var operatorSeries = regexp.MustCompile(`qdrant_operator_[a-z_]+`)

type alertRule struct {
	Alert string `json:"alert"`
	Expr  string `json:"expr"`
}

type ruleGroup struct {
	Name  string      `json:"name"`
	Rules []alertRule `json:"rules"`
}

type prometheusRule struct {
	Spec struct {
		Groups []ruleGroup `json:"groups"`
	} `json:"spec"`
}

func alerts(t *testing.T, sets ...string) map[string]string {
	t.Helper()
	rule := convert[prometheusRule](t, only(t, mustRender(t, sets...), "PrometheusRule"))
	found := map[string]string{}
	for _, group := range rule.Spec.Groups {
		for _, rule := range group.Rules {
			found[rule.Alert] = rule.Expr
		}
	}
	return found
}

func exportedSeries(t *testing.T) []string {
	t.Helper()
	registry := prometheus.NewRegistry()
	metrics, err := controller.NewMetrics(registry)
	if err != nil {
		t.Fatalf("metrics: %v", err)
	}
	metrics.ReconcileFailed(domain.Backups)
	metrics.OperationFinished(domain.Backups, "failed", time.Second)
	metrics.SetClusterStatus("ns", "demo", domain.ClusterStatus{
		Phase:      domain.PhaseRunning,
		Conditions: []domain.Condition{{Type: "Ready", Status: domain.ConditionTrue, Reason: "AllReplicasReady"}},
	})
	metrics.SetWaiting(domain.Collections, "ns", "orphan", true)
	metrics.SetScheduleStatus("ns", "nightly", time.Unix(1, 0), domain.BackupScheduleStatus{
		Phase:            domain.ScheduleActive,
		LastBackupStatus: domain.BackupCompleted,
		LastBackupTime:   time.Unix(1, 0),
	})
	families, err := registry.Gather()
	if err != nil {
		t.Fatalf("gather: %v", err)
	}
	names := make([]string, 0, len(families)*3)
	for _, family := range families {
		names = append(names, family.GetName(), family.GetName()+"_bucket", family.GetName()+"_count")
	}
	return names
}

func TestPrometheusRuleIsOffByDefault(t *testing.T) {
	if found := ofKind(mustRender(t), "PrometheusRule"); len(found) != 0 {
		t.Fatalf("want no PrometheusRule by default, got %d", len(found))
	}
	if found := ofKind(mustRender(t, "prometheusRule.enabled=true", "metrics.enabled=false"), "PrometheusRule"); len(found) != 0 {
		t.Fatalf("want no PrometheusRule without metrics, got %d", len(found))
	}
}

// helm upgrade --reuse-values keeps the values of a release made before prometheusRule existed.
func TestValuesWithoutPrometheusRuleStillRender(t *testing.T) {
	if found := ofKind(mustRender(t, "prometheusRule=null"), "PrometheusRule"); len(found) != 0 {
		t.Fatalf("want no PrometheusRule, got %d", len(found))
	}
}

func TestPrometheusRuleCarriesTheSelectorLabels(t *testing.T) {
	rule := only(t, mustRender(t, "prometheusRule.enabled=true", "prometheusRule.labels.release=kube-prometheus-stack"), "PrometheusRule")
	if rule.GetNamespace() != releaseNamespace {
		t.Fatalf("namespace = %q", rule.GetNamespace())
	}
	if got := rule.GetLabels()["release"]; got != "kube-prometheus-stack" {
		t.Fatalf("release label = %q", got)
	}
	if got := rule.GetLabels()["app.kubernetes.io/name"]; got == "" {
		t.Fatalf("chart labels missing: %v", rule.GetLabels())
	}
}

func TestEveryAlertQueriesSeriesTheOperatorExports(t *testing.T) {
	exported := exportedSeries(t)
	found := alerts(t, "prometheusRule.enabled=true")
	if len(found) < 10 {
		t.Fatalf("want the full alert set, got %v", found)
	}
	for alert, expr := range found {
		for _, series := range operatorSeries.FindAllString(expr, -1) {
			if !slices.Contains(exported, series) {
				t.Errorf("%s queries %s, which the operator does not export", alert, series)
			}
		}
	}
}

func TestAlertThresholdsFollowTheValues(t *testing.T) {
	defaults := alerts(t, "prometheusRule.enabled=true")
	if !strings.HasSuffix(defaults["QdrantBackupScheduleStale"], "> 93600") {
		t.Fatalf("default schedule age: %s", defaults["QdrantBackupScheduleStale"])
	}
	if !strings.Contains(defaults["QdrantOperatorDown"], `job="qdrant-operator-metrics", namespace="qdrant-system"`) {
		t.Fatalf("default operator job: %s", defaults["QdrantOperatorDown"])
	}
	tuned := alerts(t, "prometheusRule.enabled=true", "prometheusRule.backupMaxAgeHours=170", "prometheusRule.operatorJob=operator")
	if !strings.HasSuffix(tuned["QdrantBackupScheduleStale"], "> 612000") {
		t.Fatalf("tuned schedule age: %s", tuned["QdrantBackupScheduleStale"])
	}
	if !strings.Contains(tuned["QdrantOperatorDown"], `job="operator"`) {
		t.Fatalf("tuned operator job: %s", tuned["QdrantOperatorDown"])
	}
}

// The operator's series carry the resource's namespace; without honorLabels the scrape renames it to exported_namespace.
func TestServiceMonitorKeepsTheResourceNamespaceLabel(t *testing.T) {
	monitor := only(t, mustRender(t, "metrics.serviceMonitor.enabled=true"), "ServiceMonitor")
	endpoints, _, err := unstructured.NestedSlice(monitor.Object, "spec", "endpoints")
	if err != nil || len(endpoints) != 1 {
		t.Fatalf("endpoints: %v %v", endpoints, err)
	}
	endpoint, _ := endpoints[0].(map[string]any)
	if endpoint["honorLabels"] != true {
		t.Fatalf("want honorLabels true, got %v", endpoint)
	}
}
