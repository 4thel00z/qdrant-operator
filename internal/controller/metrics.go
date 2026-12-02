package controller

import (
	"fmt"
	"strings"
	"time"

	"github.com/prometheus/client_golang/prometheus"

	"github.com/4thel00z/qdrant-operator/internal/domain"
)

var (
	durationBuckets = []float64{1, 5, 15, 60, 300, 900, 3600, 14400}
	clusterPhases   = []domain.ClusterPhase{
		domain.PhasePending,
		domain.PhaseRunning,
		domain.PhaseFailed,
		domain.PhaseUpgrading,
		domain.PhaseTerminating,
	}
	reconciledKinds = []domain.ResourceKind{domain.Clusters, domain.Schedules, domain.Collections, domain.AccessKeys}
	operationKinds  = []domain.ResourceKind{domain.Backups, domain.Restores, domain.Migrations}
	outcomes        = []string{"completed", "failed"}
)

// Metrics are the operator's own Prometheus series, with the names the Python operator exported.
type Metrics struct {
	ReconcileErrors   *prometheus.CounterVec
	Operations        *prometheus.CounterVec
	OperationDuration *prometheus.HistogramVec
	ClusterPhase      *prometheus.GaugeVec
	ClusterCondition  *prometheus.GaugeVec
	ScheduleCompleted *prometheus.GaugeVec
	ResourceWaiting   *prometheus.GaugeVec
}

func NewMetrics(registerer prometheus.Registerer) (*Metrics, error) {
	metrics := &Metrics{
		ReconcileErrors: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "qdrant_operator_reconcile_errors_total",
			Help: "Failed handler invocations",
		}, []string{"kind"}),
		Operations: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "qdrant_operator_operations_total",
			Help: "Finished backups, restores and migrations by outcome",
		}, []string{"kind", "outcome"}),
		OperationDuration: prometheus.NewHistogramVec(prometheus.HistogramOpts{
			Name:    "qdrant_operator_operation_duration_seconds",
			Help:    "Wall time of backups, restores and migrations",
			Buckets: durationBuckets,
		}, []string{"kind"}),
		ClusterPhase: prometheus.NewGaugeVec(prometheus.GaugeOpts{
			Name: "qdrant_operator_cluster_phase",
			Help: "1 for the phase a QdrantCluster is in, 0 for the others",
		}, []string{"namespace", "name", "phase"}),
		ClusterCondition: prometheus.NewGaugeVec(prometheus.GaugeOpts{
			Name: "qdrant_operator_cluster_condition",
			Help: "1 for each condition a QdrantCluster reports, with its status and reason",
		}, []string{"namespace", "name", "type", "status", "reason"}),
		ScheduleCompleted: prometheus.NewGaugeVec(prometheus.GaugeOpts{
			Name: "qdrant_operator_schedule_last_completed_backup_timestamp_seconds",
			Help: "Completion time of the newest completed backup of a QdrantBackupSchedule, or its creation time until one completes",
		}, []string{"namespace", "name"}),
		ResourceWaiting: prometheus.NewGaugeVec(prometheus.GaugeOpts{
			Name: "qdrant_operator_resource_waiting",
			Help: "1 while a resource waits for a cluster, source or secret that is missing, not ready or unreachable",
		}, []string{"kind", "namespace", "name"}),
	}
	collectors := []prometheus.Collector{
		metrics.ReconcileErrors, metrics.Operations, metrics.OperationDuration,
		metrics.ClusterPhase, metrics.ClusterCondition, metrics.ScheduleCompleted, metrics.ResourceWaiting,
	}
	for _, collector := range collectors {
		if err := registerer.Register(collector); err != nil {
			return nil, fmt.Errorf("register operator metrics: %w", err)
		}
	}
	metrics.startCountersAtZero()
	return metrics, nil
}

// startCountersAtZero exports every counter series before its first event, since increase() and rate() ignore
// the first sample of a series and would miss a counter that appears at 1.
func (m *Metrics) startCountersAtZero() {
	for _, kind := range reconciledKinds {
		m.ReconcileErrors.WithLabelValues(kind.Kind)
	}
	for _, kind := range operationKinds {
		for _, outcome := range outcomes {
			m.Operations.WithLabelValues(kind.Kind, outcome)
		}
	}
}

func (m *Metrics) ReconcileFailed(kind domain.ResourceKind) {
	m.ReconcileErrors.WithLabelValues(kind.Kind).Inc()
}

// OperationFinished counts a backup, restore or migration under its final phase in lower case.
func (m *Metrics) OperationFinished(kind domain.ResourceKind, outcome string, elapsed time.Duration) {
	m.Operations.WithLabelValues(kind.Kind, strings.ToLower(outcome)).Inc()
	m.OperationDuration.WithLabelValues(kind.Kind).Observe(elapsed.Seconds())
}

// SetClusterStatus exports the phase and replaces the condition series of one cluster.
func (m *Metrics) SetClusterStatus(namespace, name string, status domain.ClusterStatus) {
	for _, candidate := range clusterPhases {
		value := 0.0
		if candidate == status.Phase {
			value = 1
		}
		m.ClusterPhase.WithLabelValues(namespace, name, string(candidate)).Set(value)
	}
	m.ClusterCondition.DeletePartialMatch(prometheus.Labels{"namespace": namespace, "name": name})
	for _, condition := range status.Conditions {
		m.ClusterCondition.WithLabelValues(namespace, name, condition.Type, string(condition.Status), condition.Reason).Set(1)
	}
}

func (m *Metrics) ForgetCluster(namespace, name string) {
	for _, candidate := range clusterPhases {
		m.ClusterPhase.DeleteLabelValues(namespace, name, string(candidate))
	}
	m.ClusterCondition.DeletePartialMatch(prometheus.Labels{"namespace": namespace, "name": name})
}

// SetScheduleStatus exports the newest completed backup of an active schedule, or the schedule's creation
// time until one completes; a suspended schedule has no series.
func (m *Metrics) SetScheduleStatus(namespace, name string, created time.Time, status domain.BackupScheduleStatus) {
	if status.Phase == domain.ScheduleSuspended {
		m.ScheduleCompleted.DeleteLabelValues(namespace, name)
		return
	}
	completed := status.LastCompleted()
	if completed.IsZero() {
		completed = created
	}
	m.ScheduleCompleted.WithLabelValues(namespace, name).Set(float64(completed.Unix()))
}

func (m *Metrics) ForgetSchedule(namespace, name string) {
	m.ScheduleCompleted.DeleteLabelValues(namespace, name)
}

func (m *Metrics) SetWaiting(kind domain.ResourceKind, namespace, name string, waiting bool) {
	if !waiting {
		m.ResourceWaiting.DeleteLabelValues(kind.Kind, namespace, name)
		return
	}
	m.ResourceWaiting.WithLabelValues(kind.Kind, namespace, name).Set(1)
}
