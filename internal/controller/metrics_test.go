package controller_test

import (
	"testing"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/testutil"

	"github.com/4thel00z/qdrant-operator/internal/controller"
	"github.com/4thel00z/qdrant-operator/internal/domain"
)

func newMetrics(t *testing.T) *controller.Metrics {
	t.Helper()
	metrics, err := controller.NewMetrics(prometheus.NewRegistry())
	if err != nil {
		t.Fatal(err)
	}
	return metrics
}

func TestClusterConditionsReplaceTheirPreviousSeries(t *testing.T) {
	metrics := newMetrics(t)
	metrics.SetClusterStatus("search", "db", domain.ClusterStatus{Phase: domain.PhaseUpgrading, Conditions: []domain.Condition{
		{Type: "Progressing", Status: domain.ConditionFalse, Reason: "HelmApplyFailed"},
		{Type: "ScaleDownUnsafe", Status: domain.ConditionTrue, Reason: "ShardsOnRemovedPeers"},
	}})
	metrics.SetClusterStatus("search", "other", domain.ClusterStatus{Phase: domain.PhaseRunning, Conditions: []domain.Condition{
		{Type: "Ready", Status: domain.ConditionTrue, Reason: "AllReplicasReady"},
	}})

	metrics.SetClusterStatus("search", "db", domain.ClusterStatus{Phase: domain.PhaseRunning, Conditions: []domain.Condition{
		{Type: "Progressing", Status: domain.ConditionFalse, Reason: "RolloutComplete"},
	}})

	if got := testutil.CollectAndCount(metrics.ClusterCondition); got != 2 {
		t.Errorf("condition series %d, want 2", got)
	}
	if got := testutil.ToFloat64(metrics.ClusterCondition.WithLabelValues("search", "db", "Progressing", "False", "RolloutComplete")); got != 1 {
		t.Errorf("current condition %v", got)
	}
	if got := testutil.ToFloat64(metrics.ClusterPhase.WithLabelValues("search", "db", "Running")); got != 1 {
		t.Errorf("running %v", got)
	}

	metrics.ForgetCluster("search", "db")

	if got := testutil.CollectAndCount(metrics.ClusterCondition); got != 1 {
		t.Errorf("condition series after forget %d, want the other cluster's 1", got)
	}
	if got := testutil.CollectAndCount(metrics.ClusterPhase); got != 5 {
		t.Errorf("phase series after forget %d, want the other cluster's 5", got)
	}
}

func TestOperationOutcomesAreLowerCase(t *testing.T) {
	metrics := newMetrics(t)
	metrics.OperationFinished(domain.Backups, string(domain.BackupCompleted), time.Second)
	metrics.OperationFinished(domain.Backups, string(domain.BackupFailed), time.Second)
	metrics.OperationFinished(domain.Backups, "failed", time.Second)

	if got := testutil.ToFloat64(metrics.Operations.WithLabelValues(domain.Backups.Kind, "failed")); got != 2 {
		t.Errorf("failed %v", got)
	}
	if got := testutil.ToFloat64(metrics.Operations.WithLabelValues(domain.Backups.Kind, "completed")); got != 1 {
		t.Errorf("completed %v", got)
	}
	if got := testutil.CollectAndCount(metrics.Operations); got != 6 {
		t.Errorf("series %d, want the 6 lower-case ones only", got)
	}
}

func TestScheduleCompletionStartsAtTheScheduleCreationTime(t *testing.T) {
	metrics := newMetrics(t)
	created := time.Date(2026, 11, 30, 9, 0, 0, 0, time.UTC)
	metrics.SetScheduleStatus("search", "nightly", created, domain.BackupScheduleStatus{Phase: domain.ScheduleActive})
	if got := testutil.ToFloat64(metrics.ScheduleCompleted.WithLabelValues("search", "nightly")); got != float64(created.Unix()) {
		t.Errorf("timestamp before a completed backup %v, want the creation time", got)
	}
	failed := domain.BackupScheduleStatus{Phase: domain.ScheduleActive, LastBackupStatus: domain.BackupFailed, LastBackupTime: created.Add(time.Hour)}
	metrics.SetScheduleStatus("search", "nightly", created, failed)
	if got := testutil.ToFloat64(metrics.ScheduleCompleted.WithLabelValues("search", "nightly")); got != float64(created.Unix()) {
		t.Errorf("timestamp after a failed backup %v, want the creation time", got)
	}
}

func TestScheduleCompletionIsExportedOnlyForActiveSchedules(t *testing.T) {
	metrics := newMetrics(t)
	created := time.Date(2026, 11, 30, 9, 0, 0, 0, time.UTC)
	completed := time.Date(2026, 12, 1, 2, 0, 0, 0, time.UTC)
	active := domain.BackupScheduleStatus{Phase: domain.ScheduleActive, LastBackupStatus: domain.BackupCompleted, LastBackupTime: completed}
	metrics.SetScheduleStatus("search", "nightly", created, active)
	if got := testutil.ToFloat64(metrics.ScheduleCompleted.WithLabelValues("search", "nightly")); got != float64(completed.Unix()) {
		t.Errorf("timestamp %v", got)
	}
	suspended := active
	suspended.Phase = domain.ScheduleSuspended
	metrics.SetScheduleStatus("search", "nightly", created, suspended)
	if got := testutil.CollectAndCount(metrics.ScheduleCompleted); got != 0 {
		t.Errorf("series while suspended %d", got)
	}
	metrics.SetScheduleStatus("search", "nightly", created, active)
	metrics.ForgetSchedule("search", "nightly")
	if got := testutil.CollectAndCount(metrics.ScheduleCompleted); got != 0 {
		t.Errorf("series after forget %d", got)
	}
}

func TestCountersExistAtZeroBeforeTheFirstEvent(t *testing.T) {
	metrics := newMetrics(t)
	for _, kind := range []domain.ResourceKind{domain.Backups, domain.Restores, domain.Migrations} {
		for _, outcome := range []string{"completed", "failed"} {
			if got := testutil.ToFloat64(metrics.Operations.WithLabelValues(kind.Kind, outcome)); got != 0 {
				t.Errorf("%s %s = %v, want 0", kind.Kind, outcome, got)
			}
		}
	}
	if got := testutil.CollectAndCount(metrics.Operations); got != 6 {
		t.Errorf("operation series %d, want 6", got)
	}
	if got := testutil.CollectAndCount(metrics.ReconcileErrors); got != 4 {
		t.Errorf("reconcile error series %d, want 4", got)
	}
}
