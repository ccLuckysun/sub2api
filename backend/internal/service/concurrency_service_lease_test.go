//go:build unit

package service

import (
	"context"
	"errors"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	pkghttputil "github.com/Wei-Shaw/sub2api/internal/pkg/httputil"
	"github.com/stretchr/testify/require"
)

type memberTestCache struct {
	stubConcurrencyCacheForTest
	mu          sync.Mutex
	waiters     map[string]string
	freed       []string
	refreshed   []string
	slotRefresh func(string, string) (bool, error)
}

func (c *memberTestCache) LeaseDurations() (time.Duration, time.Duration) {
	return 90 * time.Second, 30 * time.Second
}
func (c *memberTestCache) RefreshSlot(_ context.Context, kind string, _ int64, token string) (bool, error) {
	return c.slotRefresh(kind, token)
}
func (c *memberTestCache) AcquireWait(_ context.Context, kind string, _ int64, max int, token string) (bool, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if len(c.waiters) >= max {
		return false, nil
	}
	c.waiters[token] = kind
	return true, nil
}
func (c *memberTestCache) RefreshWait(_ context.Context, kind string, _ int64, token string) (bool, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.refreshed = append(c.refreshed, token)
	return c.waiters[token] == kind, nil
}
func (c *memberTestCache) ReleaseWait(ctx context.Context, kind string, _ int64, token string) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	if ctx.Err() != nil || c.waiters[token] != kind {
		return errors.New("not owner")
	}
	delete(c.waiters, token)
	c.freed = append(c.freed, token)
	return nil
}

func TestConcurrencyLease_WaitersReleaseOnlyOwnToken(t *testing.T) {
	for _, kind := range []string{"user", "account"} {
		t.Run(kind, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				cache := &memberTestCache{waiters: map[string]string{}}
				svc := NewConcurrencyService(cache)
				join := svc.BeginUserWait
				if kind == "account" {
					join = svc.BeginAccountWait
				}
				ctx, cancel := context.WithCancel(context.Background())
				defer cancel()
				one, ok := join(ctx, 17, 2)
				require.True(t, ok)
				two, ok := join(context.Background(), 17, 2)
				require.True(t, ok)
				defer two()
				full, ok := join(context.Background(), 17, 2)
				require.False(t, ok)
				require.Nil(t, full)
				require.Len(t, cache.waiters, 2)
				cancel()
				synctest.Wait()
				require.Len(t, cache.waiters, 1)
				go one()
				go one()
				synctest.Wait()
				require.Len(t, cache.freed, 1)
				require.Len(t, cache.waiters, 1)
				time.Sleep(31 * time.Second)
				synctest.Wait()
				require.Len(t, cache.refreshed, 3)
				for _, token := range cache.refreshed {
					require.Equal(t, kind, cache.waiters[token])
					require.NotEqual(t, cache.freed[0], token)
				}
				two()
				two()
				time.Sleep(60 * time.Second)
				require.Len(t, cache.freed, 2)
				require.Len(t, cache.refreshed, 3)
				require.Empty(t, cache.waiters)
			})
		})
	}
}

func TestConcurrencyLease_SurvivesPollContextAndStopsOnce(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		var tokens []string
		cache := &memberTestCache{slotRefresh: func(kind, token string) (bool, error) {
			tokens = append(tokens, token)
			return kind == "account", nil
		}}
		cache.acquireResult = true
		svc := NewConcurrencyService(cache)
		ctx, cancel := context.WithTimeout(context.Background(), time.Second)
		slot, err := svc.AcquireAccountSlot(ctx, 27, 1)
		cancel()
		require.NoError(t, err)
		require.True(t, slot.Acquired)
		time.Sleep(101 * time.Second)
		synctest.Wait()
		require.Len(t, tokens, 5)
		for range 8 {
			go slot.ReleaseFunc()
		}
		synctest.Wait()
		require.Equal(t, []int64{27}, cache.releasedAccountIDs)
		for _, token := range tokens {
			require.Equal(t, cache.releasedRequestIDs[0], token)
		}
		time.Sleep(120 * time.Second)
		require.Len(t, tokens, 5)
	})
}

func TestConcurrencyLease_LossCancelsRequestAndDetachedUpstream(t *testing.T) {
	for _, mode := range []string{"missing", "timeout", "temporary", "stats_only"} {
		t.Run(mode, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				ctx, finish := pkghttputil.WithConcurrencyScope(context.Background())
				defer finish()
				upstream, releaseAttempt := pkghttputil.NewUpstreamAttemptContext(pkghttputil.DetachUpstreamContext(ctx), 3*time.Minute)
				defer releaseAttempt()
				var attempts int
				cache := &memberTestCache{slotRefresh: func(kind, token string) (bool, error) {
					attempts++
					switch mode {
					case "timeout":
						return false, context.DeadlineExceeded
					case "temporary":
						if attempts == 1 {
							return false, context.DeadlineExceeded
						}
						return true, nil
					default:
						return false, nil
					}
				}}
				cache.acquireResult = true
				svc := NewConcurrencyService(cache)
				if mode == "stats_only" {
					defer svc.TrackAPIKeySlot(ctx, 6)()
				} else {
					poll, cancel := context.WithCancel(ctx)
					slot, err := svc.AcquireUserSlot(poll, 9, 1)
					cancel()
					require.NoError(t, err)
					defer slot.ReleaseFunc()
				}
				time.Sleep(89 * time.Second)
				synctest.Wait()
				require.Positive(t, attempts)
				switch mode {
				case "temporary", "stats_only":
					require.NoError(t, ctx.Err())
					require.NoError(t, upstream.Err())
				default:
					require.ErrorIs(t, context.Cause(ctx), pkghttputil.ErrConcurrencyLeaseLost)
					require.ErrorIs(t, upstream.Err(), context.Canceled)
					if mode == "missing" {
						require.Equal(t, 1, attempts)
					}
				}
			})
		})
	}
}

func TestConcurrencyLease_WatchdogDoesNotWaitForStalledRefresh(t *testing.T) {
	for _, mode := range []string{"watchdog", "stop_then_owned", "stop_then_missing"} {
		t.Run(mode, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				var calls, losses int
				entered := make(chan context.Context, 1)
				unblock := make(chan struct{})
				stop := renewMember(60*time.Second, time.Now(), "user", 7, "owner",
					func(ctx context.Context, _ string, _ int64, _ string) (bool, error) {
						calls++
						entered <- ctx
						<-unblock // Simulate a transport ignoring its own deadline.
						return mode != "stop_then_missing", nil
					}, func() { losses++ })
				defer stop()
				attempt := <-entered
				defer close(unblock)
				wantLosses := 0
				if mode == "watchdog" {
					// First refresh starts at 20s. Loss must be signaled at
					// 58s, before the 60s TTL even with Redis still blocked.
					time.Sleep(37 * time.Second)
					require.Zero(t, losses)
					time.Sleep(1500 * time.Millisecond)
					synctest.Wait()
					wantLosses = 1
					require.Equal(t, wantLosses, losses)
				} else {
					stop()
					require.ErrorIs(t, attempt.Err(), context.Canceled)
				}
				unblock <- struct{}{}
				synctest.Wait()
				time.Sleep(2 * time.Minute)
				synctest.Wait()
				require.Equal(t, 1, calls)
				require.Equal(t, wantLosses, losses)
			})
		})
	}
}
