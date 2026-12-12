//go:build unit

package service

import (
	"context"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/stretchr/testify/require"
)

func TestLiveSlotTrackingIsScopedAndReleaseIsOwnerSpecific(t *testing.T) {
	cache := &stubConcurrencyCacheForTest{acquireResult: true}
	svc := NewConcurrencyService(cache)
	parent := context.Background()
	scope := WithLiveSlotTracking(parent)
	user, err := svc.AcquireUserSlot(scope, 1, 1)
	require.NoError(t, err)
	defer user.ReleaseFunc()
	ctx, cancel := context.WithTimeout(scope, time.Minute)
	defer cancel()
	one, err := svc.AcquireAccountSlot(ctx, 1, 2)
	require.NoError(t, err)
	defer one.ReleaseFunc()
	owner := RegularSlotToken(scope, "account", 1)
	require.NotEmpty(t, owner)
	require.NotEmpty(t, RegularSlotToken(ctx, "user", 1))
	require.NotEqual(t, owner, RegularSlotToken(ctx, "user", 1))
	require.Empty(t, RegularSlotToken(ctx, "account", 2))
	require.Empty(t, RegularSlotToken(parent, "account", 1))
	require.Empty(t, RegularSlotToken(WithLiveSlotTracking(parent), "account", 1))
	two, err := svc.AcquireAccountSlot(ctx, 1, 2)
	require.NoError(t, err)
	defer two.ReleaseFunc()
	one.ReleaseFunc()
	current := RegularSlotToken(scope, "account", 1)
	require.NotEmpty(t, current)
	require.NotEqual(t, owner, current)
	require.Equal(t, owner, RegularSlotToken(WithRegularSlotToken(ctx, "account", 1, owner), "account", 1))
	require.Equal(t, current, RegularSlotToken(ctx, "account", 1))
	two.ReleaseFunc()
	user.ReleaseFunc()
	require.Empty(t, RegularSlotToken(ctx, "account", 1))
	require.Empty(t, RegularSlotToken(ctx, "user", 1))
}

type liveHeartbeatCache struct {
	liveTestConcurrencyCache
	refreshes atomic.Int32
	missing   atomic.Bool
}

func (c *liveHeartbeatCache) RefreshLiveLease(_ context.Context, accountID, userID, keyID int64, token string) (bool, error) {
	c.refreshes.Add(1)
	return !c.missing.Load() && accountID == 1 && userID == 2 && keyID == 3 && token == "lease", nil
}

func TestLiveLeaseSlowSetupAndStaleHandoff(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		cache := new(liveHeartbeatCache)
		svc := &OpenAIGatewayService{concurrencyService: NewConcurrencyService(cache)}
		record := &LiveCallRecord{AccountID: 1, UserID: 2, APIKeyID: 3, LeaseID: "lease"}
		ctx, stop, err := svc.keepLiveLease(context.Background(), record, time.Now())
		require.NoError(t, err)
		defer stop()
		time.Sleep(65 * time.Second)
		synctest.Wait()
		require.EqualValues(t, 3, cache.refreshes.Load())
		require.NoError(t, ctx.Err())
		cache.missing.Store(true)
		time.Sleep(20 * time.Second)
		synctest.Wait()
		require.ErrorIs(t, context.Cause(ctx), ErrLiveUnavailable)
		stop()
		_, _, err = svc.keepLiveLease(context.Background(), record, time.Time{})
		require.ErrorIs(t, err, ErrLiveUnavailable)
		time.Sleep(80 * time.Second)
		synctest.Wait()
		require.EqualValues(t, 5, cache.refreshes.Load())
	})
}

func TestLiveLeaseContinuesAcrossObserverDialRetriesUntilHandoff(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		store := new(liveTestStore)
		cache := new(liveHeartbeatCache)
		svc := &OpenAIGatewayService{
			cache:              store,
			concurrencyService: NewConcurrencyService(cache),
			// No schedulable account. Every dial fails before any network activity.
			accountRepo: &liveTestAccountRepo{},
		}
		ctx := context.Background()
		record := &LiveCallRecord{
			AccountID: 1, UserID: 2, APIKeyID: 3, LeaseID: "lease", CallHash: "observer",
			ExpiresAt: time.Now().Add(5 * time.Minute), Controller: LiveControllerPending,
		}
		require.NoError(t, store.SaveLiveCall(ctx, record, time.Hour))
		done := make(chan struct{})
		go func() {
			defer close(done)
			svc.observeLiveCall(record)
		}()
		time.Sleep(65 * time.Second)
		synctest.Wait()
		require.EqualValues(t, 4, cache.refreshes.Load()) // initial confirmation + 3 renewals
		ok, err := store.ClaimLiveController(ctx, record.CallHash, LiveControllerProxy, "new-owner")
		require.NoError(t, err)
		require.True(t, ok)
		time.Sleep(2 * time.Second)
		synctest.Wait()
		select {
		case <-done:
		default:
			t.Fatal("observer survived controller handoff")
		}
		time.Sleep(40 * time.Second)
		synctest.Wait()
		require.EqualValues(t, 4, cache.refreshes.Load())
		require.Zero(t, cache.releases)
	})
}
