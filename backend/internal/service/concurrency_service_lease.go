package service

import (
	"context"
	"sync"
	"time"

	pkghttputil "github.com/Wei-Shaw/sub2api/internal/pkg/httputil"
	"github.com/Wei-Shaw/sub2api/internal/pkg/logger"
)

// ConcurrencyLeaseCache uses opaque per-acquisition tokens. Refresh must
// return false for expired or missing owners without restoring membership.
type ConcurrencyLeaseCache interface {
	LeaseDurations() (slot, wait time.Duration)
	RefreshSlot(ctx context.Context, kind string, id int64, token string) (bool, error)
	AcquireWait(ctx context.Context, kind string, id int64, max int, token string) (bool, error)
	RefreshWait(ctx context.Context, kind string, id int64, token string) (bool, error)
	ReleaseWait(ctx context.Context, kind string, id int64, token string) error
}

type refreshMember func(context.Context, string, int64, string) (bool, error)

// renewMember schedules no goroutine until a lease actually needs renewal.
// The watchdog and release can both stop a stalled Redis attempt. Its late
// result cannot rearm either timer, and the token check in Redis prevents it
// from recreating a member after release. lost must only signal cancellation.
func renewMember(ttl time.Duration, since time.Time, kind string, id int64, token string, refresh refreshMember, lost func()) func() {
	interval := min(ttl/3, 20*time.Second)
	// Leave room for aborting an upstream before Redis admits a new owner.
	safeLifetime := ttl - min(ttl/10, 2*time.Second)
	deadline := since.Add(safeLifetime)
	var mu sync.Mutex
	var heartbeat, watchdog *time.Timer
	var inFlight context.CancelFunc
	stopLocked := func() {
		if heartbeat == nil {
			return
		}
		heartbeat.Stop()
		watchdog.Stop()
		heartbeat = nil
		if inFlight != nil {
			inFlight()
		}
	}
	expireLocked := func() {
		stopLocked()
		if lost != nil {
			lost()
		}
		logger.LegacyPrintf("service.concurrency", "Warning: %s lease no longer confirmed for %d", kind, id)
	}
	tick := func() {
		mu.Lock()
		if heartbeat == nil {
			mu.Unlock()
			return
		}
		start := time.Now()
		if !start.Before(deadline) {
			expireLocked()
			mu.Unlock()
			return
		}
		ctx, cancel := context.WithTimeout(context.Background(), min(2*time.Second, deadline.Sub(start)))
		inFlight = cancel
		mu.Unlock()

		owned, err := refresh(ctx, kind, id, token)
		cancel()

		mu.Lock()
		defer mu.Unlock()
		inFlight = nil
		if heartbeat == nil {
			return
		}
		if !time.Now().Before(deadline) || (err == nil && !owned) {
			expireLocked()
			return
		}
		if err != nil {
			// Retry only within the previous confirmation's lifetime.
			heartbeat.Reset(min(time.Second, interval, time.Until(deadline)))
			return
		}
		deadline = start.Add(safeLifetime)
		watchdog.Reset(time.Until(deadline))
		heartbeat.Reset(time.Until(start.Add(interval)))
	}
	mu.Lock()
	watchdog = time.AfterFunc(time.Until(deadline), func() {
		mu.Lock()
		defer mu.Unlock()
		// An old callback may already be runnable when Reset extends the lease.
		if heartbeat != nil && !time.Now().Before(deadline) {
			expireLocked()
		}
	})
	heartbeat = time.AfterFunc(time.Until(since.Add(interval)), tick)
	mu.Unlock()
	return func() {
		mu.Lock()
		stopLocked()
		mu.Unlock()
	}
}

func (s *ConcurrencyService) slotRelease(ctx context.Context, since time.Time, kind string, id int64, token string, release func(context.Context, int64, string) error) func() {
	var stop func()
	if cache, ok := s.cache.(ConcurrencyLeaseCache); ok {
		ttl, _ := cache.LeaseDurations()
		var lost func()
		if kind != "api_key" { // API key tracking is stats-only.
			lost = pkghttputil.ConcurrencyLeaseLoss(ctx)
		}
		stop = renewMember(ttl, since, kind, id, token, cache.RefreshSlot, lost)
	}
	return sync.OnceFunc(func() {
		if stop != nil {
			stop()
		}
		bg, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		if err := release(bg, id, token); err != nil {
			logger.LegacyPrintf("service.concurrency", "Warning: failed to release %s slot for %d: %v", kind, id, err)
		}
	})
}

// BeginUserWait returns a release function scoped to this waiter only.
func (s *ConcurrencyService) BeginUserWait(ctx context.Context, id int64, maxWait int) (release func(), allowed bool) {
	return s.beginWait(ctx, "user", id, maxWait)
}

// BeginAccountWait is the account-level equivalent of BeginUserWait.
func (s *ConcurrencyService) BeginAccountWait(ctx context.Context, id int64, maxWait int) (release func(), allowed bool) {
	return s.beginWait(ctx, "account", id, maxWait)
}

func (s *ConcurrencyService) beginWait(ctx context.Context, kind string, id int64, maxWait int) (func(), bool) {
	if s.cache == nil {
		return func() {}, true
	}
	var admitted bool
	var err error
	var release func(context.Context) error
	var stop func()
	if cache, ok := s.cache.(ConcurrencyLeaseCache); ok {
		token := generateRequestID()
		start := time.Now()
		admitted, err = cache.AcquireWait(ctx, kind, id, maxWait, token)
		if admitted && err == nil {
			_, ttl := cache.LeaseDurations()
			stop = renewMember(ttl, start, kind, id, token, cache.RefreshWait, pkghttputil.ConcurrencyLeaseLoss(ctx))
			release = func(bg context.Context) error { return cache.ReleaseWait(bg, kind, id, token) }
		}
	} else if kind == "user" { // Legacy in-memory adapters only.
		admitted, err = s.cache.IncrementWaitCount(ctx, id, maxWait)
		release = func(bg context.Context) error { return s.cache.DecrementWaitCount(bg, id) }
	} else {
		admitted, err = s.cache.IncrementAccountWaitCount(ctx, id, maxWait)
		release = func(bg context.Context) error { return s.cache.DecrementAccountWaitCount(bg, id) }
	}
	if err != nil {
		// Preserve best-effort queue accounting. A real slot is still required.
		logger.LegacyPrintf("service.concurrency", "Warning: failed to register %s waiter for %d: %v", kind, id, err)
		return func() {}, true
	}
	if !admitted {
		return nil, false
	}
	done := sync.OnceFunc(func() {
		if stop != nil {
			stop()
		}
		bg, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		if err := release(bg); err != nil {
			logger.LegacyPrintf("service.concurrency", "Warning: failed to release %s waiter for %d: %v", kind, id, err)
		}
	})
	unregister := context.AfterFunc(ctx, done)
	return func() { unregister(); done() }, true
}
