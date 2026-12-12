package httputil

import (
	"context"
	"errors"
	"sync"
	"time"
)

const DefaultUpstreamDrainTimeout = 180 * time.Second

var ErrConcurrencyLeaseLost = errors.New("gateway concurrency lease lost")

type concurrencyScopeKey struct{}
type concurrencyScope struct {
	finished context.Context
	lost     context.Context
	lose     func()
}

// WithConcurrencyScope separates a client disconnect, the end of a handler,
// and a lost Redis lease. A disconnected client can still have an upstream
// response being drained for usage. That response must retain its capacity.
func WithConcurrencyScope(parent context.Context) (context.Context, func()) {
	ctx, cancel := context.WithCancelCause(parent)
	finished, finish := context.WithCancel(context.Background())
	lost, abort := context.WithCancel(context.Background())
	scope := &concurrencyScope{finished: finished, lost: lost, lose: func() {
		abort()
		cancel(ErrConcurrencyLeaseLost)
	}}
	return context.WithValue(ctx, concurrencyScopeKey{}, scope), func() {
		finish()
		cancel(nil)
	}
}

// ConcurrencyReleaseContext binds fallback slot cleanup to the handler lifetime.
func ConcurrencyReleaseContext(ctx context.Context) context.Context {
	if scope, ok := ctx.Value(concurrencyScopeKey{}).(*concurrencyScope); ok {
		return scope.finished
	}
	return ctx
}

// ConcurrencyLeaseLoss returns the gateway's abort function. Polling contexts
// end at admission, so renewal must never depend on their Done channels.
func ConcurrencyLeaseLoss(ctx context.Context) func() {
	if ctx != nil {
		if scope, ok := ctx.Value(concurrencyScopeKey{}).(*concurrencyScope); ok {
			return scope.lose
		}
	}
	return nil
}

type upstreamDrainKey struct{}
type upstreamDrainPolicy struct {
	client  context.Context
	timeout time.Duration
}

// DetachUpstreamContext keeps billing reads alive after the client leaves. It
// records the original cancellation signal without starting a timer or changing
// existing construction-time release semantics. The transport owns the actual
// attempt lifetime and installs the bounded drain when sending the request.
func DetachUpstreamContext(ctx context.Context, timeout ...time.Duration) context.Context {
	if ctx == nil {
		ctx = context.Background()
	}
	policy := upstreamDrainPolicy{client: ctx}
	if previous, ok := ctx.Value(upstreamDrainKey{}).(upstreamDrainPolicy); ok {
		policy = previous
	}
	if len(timeout) > 0 && timeout[0] > 0 {
		policy.timeout = timeout[0]
	}
	return context.WithValue(context.WithoutCancel(ctx), upstreamDrainKey{}, policy)
}

// NewUpstreamAttemptContext starts a total drain budget when the original client
// context is cancelled. Incoming bytes do not extend this budget. Until then the
// request may stream for arbitrarily long, and late usage remains readable
// throughout the drain window. release must run on error or response-body close.
func NewUpstreamAttemptContext(parent context.Context, defaultTimeout time.Duration) (context.Context, context.CancelFunc) {
	ctx, cancel := context.WithCancel(parent)
	// The client may already be disconnected, so a second cancellation of
	// policy.client cannot communicate a later lease loss to a detached read.
	if scope, ok := parent.Value(concurrencyScopeKey{}).(*concurrencyScope); ok {
		if scope.lost.Err() != nil {
			cancel()
			return ctx, cancel
		}
		stop := context.AfterFunc(scope.lost, cancel)
		baseCancel := cancel
		cancel = func() { stop(); baseCancel() }
	}
	policy, ok := parent.Value(upstreamDrainKey{}).(upstreamDrainPolicy)
	if !ok || policy.client.Done() == nil {
		return ctx, cancel
	}
	timeout := policy.timeout
	if timeout <= 0 {
		timeout = defaultTimeout
	}
	if timeout <= 0 {
		timeout = DefaultUpstreamDrainTimeout
	}
	var mu sync.Mutex
	var timer *time.Timer
	closed := false
	startDrain := func() {
		mu.Lock()
		defer mu.Unlock()
		if !closed {
			timer = time.AfterFunc(timeout, cancel)
		}
	}
	stop := context.AfterFunc(policy.client, startDrain)
	return ctx, func() {
		stop()
		mu.Lock()
		closed = true
		if timer != nil {
			timer.Stop()
		}
		mu.Unlock()
		cancel()
	}
}
