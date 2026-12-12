package repository

import (
	"context"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
	"github.com/stretchr/testify/require"
)

func TestLiveLeaseReplacesRegularSlotsAndCountsTowardLimits(t *testing.T) {
	redisServer := miniredis.RunT(t)
	client := redis.NewClient(&redis.Options{Addr: redisServer.Addr()})
	regular := NewConcurrencyCache(client, 15, 900)
	live, ok := regular.(service.LiveConcurrencyCache)
	require.True(t, ok)
	ctx := context.Background()

	accountAcquired, err := regular.AcquireAccountSlot(ctx, 10, 1, "regular-account")
	require.NoError(t, err)
	require.True(t, accountAcquired)
	userAcquired, err := regular.AcquireUserSlot(ctx, 20, 1, "regular-user")
	require.NoError(t, err)
	require.True(t, userAcquired)

	ctx = service.WithRegularSlotToken(ctx, "account", 10, "regular-account")
	ctx = service.WithRegularSlotToken(ctx, "user", 20, "regular-user")
	acquired, err := live.AcquireLiveLease(ctx, 10, 1, 20, 1, 30, "live-lease", true)
	require.NoError(t, err)
	require.True(t, acquired)
	require.NoError(t, regular.ReleaseAccountSlot(ctx, 10, "regular-account"))
	require.NoError(t, regular.ReleaseUserSlot(ctx, 20, "regular-user"))

	accountCount, err := regular.GetAccountConcurrency(ctx, 10)
	require.NoError(t, err)
	require.Equal(t, 1, accountCount)
	userCount, err := regular.GetUserConcurrency(ctx, 20)
	require.NoError(t, err)
	require.Equal(t, 1, userCount)
	accountAcquired, err = regular.AcquireAccountSlot(ctx, 10, 1, "ordinary-blocked")
	require.NoError(t, err)
	require.False(t, accountAcquired)

	refreshed, err := live.RefreshLiveLease(ctx, 10, 20, 30, "live-lease")
	require.NoError(t, err)
	require.True(t, refreshed)
	require.NoError(t, live.ReleaseLiveLease(ctx, 10, 20, 30, "live-lease"))
	accountAcquired, err = regular.AcquireAccountSlot(ctx, 10, 1, "ordinary-allowed")
	require.NoError(t, err)
	require.True(t, accountAcquired)
}

func TestLiveLeaseExpiresWithoutRefresh(t *testing.T) {
	redisServer := miniredis.RunT(t)
	client := redis.NewClient(&redis.Options{Addr: redisServer.Addr()})
	regular := NewConcurrencyCache(client, 15, 900)
	live, ok := regular.(service.LiveConcurrencyCache)
	require.True(t, ok)
	ctx := context.Background()

	acquired, err := live.AcquireLiveLease(ctx, 10, 1, 20, 1, 30, "expired-live", false)
	require.NoError(t, err)
	require.True(t, acquired)

	redisServer.FastForward(61 * time.Second)
	acquired, err = regular.AcquireAccountSlot(ctx, 10, 1, "ordinary-after-expiry")
	require.NoError(t, err)
	require.True(t, acquired)
	refreshed, err := live.RefreshLiveLease(ctx, 10, 20, 30, "expired-live")
	require.NoError(t, err)
	require.False(t, refreshed)
}

func TestLiveLeaseRequiresBothUnexpiredOwners(t *testing.T) {
	for _, stale := range []string{"user", "account"} {
		t.Run(stale, func(t *testing.T) {
			c, r := newLeaseCache(t)
			start := time.Unix(1900000000, 0)
			r.SetTime(start)
			ctx := t.Context()
			for _, kind := range []string{"account", "user"} {
				ok, err := c.lease(ctx, kind, 10, "acquire", kind+"-holder", 2)
				require.NoError(t, err)
				require.True(t, ok)
				ctx = service.WithRegularSlotToken(ctx, kind, 10, kind+"-holder")
			}
			reject := func(request context.Context) {
				t.Helper()
				ok, err := c.AcquireLiveLease(request, 10, 2, 10, 2, 30, "unexpected", true)
				require.NoError(t, err)
				require.False(t, ok)
				n, err := c.rdb.Exists(ctx, liveAccountSlotKey(10), liveUserSlotKey(10), liveAPIKeySlotKey(30)).Result()
				require.NoError(t, err)
				require.Zero(t, n, "a failed handoff must not populate any dimension")
			}
			reject(t.Context())
			reject(service.WithRegularSlotToken(ctx, stale, 10, "not-an-owner"))
			r.SetTime(start.Add(40 * time.Second))
			other := "user"
			if stale == "user" {
				other = "account"
			}
			ok, err := c.RefreshSlot(ctx, other, 10, other+"-holder")
			require.NoError(t, err)
			require.True(t, ok)
			// Another process is active in the same dimension when ours expires.
			ok, err = c.lease(ctx, stale, 10, "acquire", "successor", 2)
			require.NoError(t, err)
			require.True(t, ok)
			r.SetTime(start.Add(61 * time.Second))
			reject(ctx)
			ok, err = c.RefreshSlot(ctx, stale, 10, "successor")
			require.NoError(t, err)
			require.True(t, ok)
			fresh := service.WithRegularSlotToken(ctx, stale, 10, "successor")
			ok, err = c.AcquireLiveLease(fresh, 10, 1, 10, 1, 30, "valid", true)
			require.NoError(t, err)
			require.True(t, ok)
		})
	}
}
