package controller

import (
	"context"
	"time"

	corev1 "k8s.io/api/core/v1"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	"github.com/4thel00z/qdrant-operator/internal/domain"
)

// WaitingReason is the reason of the Warning event a reconcile records while it waits.
const WaitingReason = "Waiting"

type waitingFlag struct{}

// RetryAfter is kopf's TemporaryError: log the reason and reconcile again after delay.
func RetryAfter(ctx context.Context, err error, delay time.Duration) (ctrl.Result, error) {
	log.FromContext(ctx).Info("retrying later", "reason", err.Error(), "after", delay.String())
	return ctrl.Result{RequeueAfter: delay}, nil
}

// Interrupted reports a cancelled context, from shutdown or a lost lease, so the caller returns
// without recording the run as failed.
func Interrupted(ctx context.Context) bool {
	return ctx.Err() != nil
}

// Every requeues a level-triggered kind after interval.
func Every(interval time.Duration) (ctrl.Result, error) {
	return ctrl.Result{RequeueAfter: interval}, nil
}

// Stop is kopf's PermanentError for one-shot kinds: no requeue until the object changes.
func Stop(err error) (ctrl.Result, error) {
	return ctrl.Result{}, reconcile.TerminalError(err)
}

// WaitFor requeues a reconcile that depends on a cluster, source or secret that is missing, not ready
// or unreachable. It records the reason as a Warning event, and TrackWaiting exports the wait.
func (d Dependencies) WaitFor(ctx context.Context, object client.Object, err error, delay time.Duration) (ctrl.Result, error) {
	if waiting, ok := ctx.Value(waitingFlag{}).(*bool); ok {
		*waiting = true
	}
	d.Recorder.Eventf(object, nil, corev1.EventTypeWarning, WaitingReason, "Reconcile", "%s", err.Error())
	return RetryAfter(ctx, err, delay)
}

// TrackWaiting sets qdrant_operator_resource_waiting to 1 while the last reconcile of an object ended in
// WaitFor, and removes the series after any other outcome.
type TrackWaiting struct {
	Reconciler reconcile.Reconciler
	Kind       domain.ResourceKind
	Metrics    *Metrics
}

func (t TrackWaiting) Reconcile(ctx context.Context, request reconcile.Request) (reconcile.Result, error) {
	waiting := false
	result, err := t.Reconciler.Reconcile(context.WithValue(ctx, waitingFlag{}, &waiting), request)
	if Interrupted(ctx) {
		return result, err
	}
	t.Metrics.SetWaiting(t.Kind, request.Namespace, request.Name, waiting)
	return result, err
}
