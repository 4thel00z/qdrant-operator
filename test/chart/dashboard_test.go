package chart_test

import (
	"encoding/json"
	"regexp"
	"slices"
	"strings"
	"testing"

	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
)

type dashboardTarget struct {
	Expr string `json:"expr"`
}

type dashboardPanel struct {
	Title   string            `json:"title"`
	Targets []dashboardTarget `json:"targets"`
}

type dashboardVariable struct {
	Name       string `json:"name"`
	Definition string `json:"definition"`
}

type grafanaDashboard struct {
	UID        string           `json:"uid"`
	Panels     []dashboardPanel `json:"panels"`
	Templating struct {
		List []dashboardVariable `json:"list"`
	} `json:"templating"`
}

func dashboardConfigMap(t *testing.T, sets ...string) *unstructured.Unstructured {
	t.Helper()
	return only(t, mustRender(t, append([]string{"grafanaDashboard.enabled=true"}, sets...)...), "ConfigMap")
}

func dashboard(t *testing.T) grafanaDashboard {
	t.Helper()
	content, found, err := unstructured.NestedString(dashboardConfigMap(t).Object, "data", "qdrant-operator.json")
	if err != nil || !found {
		t.Fatalf("dashboard JSON missing: %v", err)
	}
	parsed := grafanaDashboard{}
	if err := json.Unmarshal([]byte(content), &parsed); err != nil {
		t.Fatalf("dashboard JSON: %v", err)
	}
	return parsed
}

func TestGrafanaDashboardIsOffByDefault(t *testing.T) {
	if found := ofKind(mustRender(t), "ConfigMap"); len(found) != 0 {
		t.Fatalf("want no ConfigMap by default, got %d", len(found))
	}
	if found := ofKind(mustRender(t, "grafanaDashboard.enabled=true", "metrics.enabled=false"), "ConfigMap"); len(found) != 0 {
		t.Fatalf("want no dashboard without metrics, got %d", len(found))
	}
}

// helm upgrade --reuse-values keeps the values of a release made before grafanaDashboard existed.
func TestValuesWithoutGrafanaDashboardStillRender(t *testing.T) {
	if found := ofKind(mustRender(t, "grafanaDashboard=null"), "ConfigMap"); len(found) != 0 {
		t.Fatalf("want no ConfigMap, got %d", len(found))
	}
}

func TestGrafanaDashboardCarriesTheSidecarLabelAndAnnotations(t *testing.T) {
	configMap := dashboardConfigMap(t, "grafanaDashboard.annotations.grafana_folder=Qdrant")
	if configMap.GetNamespace() != releaseNamespace {
		t.Fatalf("namespace = %q", configMap.GetNamespace())
	}
	if got := configMap.GetLabels()["grafana_dashboard"]; got != "1" {
		t.Fatalf("grafana_dashboard label = %q", got)
	}
	if got := configMap.GetAnnotations()["grafana_folder"]; got != "Qdrant" {
		t.Fatalf("grafana_folder annotation = %q", got)
	}
	relabelled := dashboardConfigMap(t, "grafanaDashboard.labels.dashboards=qdrant")
	if got := relabelled.GetLabels()["dashboards"]; got != "qdrant" {
		t.Fatalf("custom label = %q", got)
	}
}

func TestEveryDashboardPanelQueriesSeriesTheOperatorExports(t *testing.T) {
	exported := exportedSeries(t)
	parsed := dashboard(t)
	if parsed.UID != "qdrant-operator" || len(parsed.Panels) < 8 {
		t.Fatalf("want the full dashboard, got uid %q with %d panels", parsed.UID, len(parsed.Panels))
	}
	for _, panel := range parsed.Panels {
		if len(panel.Targets) == 0 {
			t.Errorf("panel %q has no query", panel.Title)
		}
		for _, target := range panel.Targets {
			for _, series := range operatorSeries.FindAllString(target.Expr, -1) {
				if !slices.Contains(exported, series) {
					t.Errorf("panel %q queries %s, which the operator does not export", panel.Title, series)
				}
			}
		}
	}
	for _, variable := range parsed.Templating.List {
		for _, series := range operatorSeries.FindAllString(variable.Definition, -1) {
			if !slices.Contains(exported, series) {
				t.Errorf("variable %q queries %s, which the operator does not export", variable.Name, series)
			}
		}
	}
}

var conditionSelector = regexp.MustCompile(`qdrant_operator_cluster_condition\{([^}]*)\}`)

func panelQueries(t *testing.T, title string) string {
	t.Helper()
	for _, panel := range dashboard(t).Panels {
		if panel.Title != title {
			continue
		}
		queries := []string{}
		for _, target := range panel.Targets {
			queries = append(queries, target.Expr)
		}
		return strings.Join(queries, "\n")
	}
	t.Fatalf("no panel %q", title)
	return ""
}

func TestDashboardListsEveryConditionAnAlertFiresOn(t *testing.T) {
	for _, title := range []string{"Clusters needing attention", "Cluster conditions needing attention"} {
		queries := panelQueries(t, title)
		for alert, expr := range alerts(t, "prometheusRule.enabled=true") {
			for _, match := range conditionSelector.FindAllStringSubmatch(expr, -1) {
				want := `qdrant_operator_cluster_condition{namespace=~"$namespace", ` + match[1] + `} == 1`
				if !strings.Contains(queries, want) {
					t.Errorf("panel %q misses %s from %s", title, want, alert)
				}
			}
		}
	}
}
