package repository

import (
	"context"
	"strconv"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
	"github.com/stretchr/testify/require"
)

func newLeaseCache(t *testing.T) (*concurrencyCache, *miniredis.Miniredis) {
	t.Helper()
	r := miniredis.RunT(t)
	db := redis.NewClient(&redis.Options{Addr: r.Addr()})
	t.Cleanup(func() { _ = db.Close() })
	return NewConcurrencyCache(db, 1, 120).(*concurrencyCache), r
}

// Shared by the isolated real-Redis lab and the in-memory regression suite.
func checkWaiterTokens(t *testing.T, c *concurrencyCache, id int64) {
	t.Helper()
	ctx := t.Context()
	for _, spec := range []slotIndexSpec{userSlotIndex, accountSlotIndex} {
		kind := spec.kind
		for _, token := range []string{"one", "two", "two"} {
			ok, err := c.AcquireWait(ctx, kind, id, 2, token)
			require.NoError(t, err)
			require.True(t, ok)
		}
		ok, err := c.AcquireWait(ctx, kind, id, 2, "excess")
		require.NoError(t, err)
		require.False(t, ok)
		var sequence []int
		for _, token := range []string{"", "one", "one", "two"} {
			if token != "" {
				require.NoError(t, c.ReleaseWait(ctx, kind, id, token))
			}
			loads, err := c.batch(ctx, spec, []int64{id}, false)
			require.NoError(t, err)
			sequence = append(sequence, loads[id].waiting)
			if token == "one" {
				require.Equal(t, []string{"two"}, c.rdb.ZRange(ctx, spec.waitLeaseKey(id), 0, -1).Val())
				ok, err = c.RefreshWait(ctx, kind, id, token)
				require.NoError(t, err)
				require.False(t, ok)
			}
		}
		require.Equal(t, []int{2, 1, 1, 0}, sequence)
		require.ErrorIs(t, c.rdb.ZScore(ctx, spec.indexKey, strconv.FormatInt(id, 10)).Err(), redis.Nil)
		t.Logf("%s wait_sequence=%v", kind, sequence)
	}
}

func checkLateLeases(t *testing.T, c *concurrencyCache, id int64) {
	t.Helper()
	ctx := t.Context()
	for _, spec := range []slotIndexSpec{userSlotIndex, accountSlotIndex} {
		kind := spec.kind
		acquire := c.AcquireUserSlot
		release := c.ReleaseUserSlot
		if kind == "account" {
			acquire, release = c.AcquireAccountSlot, c.ReleaseAccountSlot
		}
		ok, err := acquire(ctx, id, 1, "old")
		require.NoError(t, err)
		require.True(t, ok)
		ok, err = c.AcquireWait(ctx, kind, id, 2, "crashed")
		require.NoError(t, err)
		require.True(t, ok)
		ok, err = c.AcquireWait(ctx, kind, id, 2, "survivor")
		require.NoError(t, err)
		require.True(t, ok)
		// Age only the crashed members. The shared key still has a positive TTL.
		now, err := c.redisUnixSeconds(ctx)
		require.NoError(t, err)
		age := func(key, token string, ttl int) {
			require.NoError(t, c.rdb.ZAddXX(ctx, key, redis.Z{Score: float64(now - int64(ttl) - 1), Member: token}).Err())
			require.Positive(t, c.rdb.TTL(ctx, key).Val())
			require.NoError(t, c.rdb.ZScore(ctx, key, token).Err())
		}
		age(spec.slotKey(id), "old", c.slotTTLSeconds)
		ok, err = c.RefreshSlot(ctx, kind, id, "old")
		require.NoError(t, err)
		require.False(t, ok, "an expired slot cannot be revived")
		ok, err = acquire(ctx, id, 1, "new")
		require.NoError(t, err)
		require.True(t, ok)
		age(spec.waitLeaseKey(id), "crashed", c.waitQueueTTLSeconds)
		ok, err = c.RefreshWait(ctx, kind, id, "crashed")
		require.NoError(t, err)
		require.False(t, ok, "an expired waiter cannot be revived")
		ok, err = c.AcquireWait(ctx, kind, id, 2, "new")
		require.NoError(t, err)
		require.True(t, ok)
		require.NoError(t, release(ctx, id, "old"))
		require.NoError(t, c.ReleaseWait(ctx, kind, id, "crashed"))
		ok, err = c.RefreshSlot(ctx, kind, id, "old")
		require.NoError(t, err)
		require.False(t, ok)
		ok, err = c.RefreshWait(ctx, kind, id, "crashed")
		require.NoError(t, err)
		require.False(t, ok)
		require.Equal(t, []string{"new"}, c.rdb.ZRange(ctx, spec.slotKey(id), 0, -1).Val())
		require.ElementsMatch(t, []string{"new", "survivor"}, c.rdb.ZRange(ctx, spec.waitLeaseKey(id), 0, -1).Val())
		ok, err = acquire(ctx, id, 1, "unexpected")
		require.NoError(t, err)
		require.False(t, ok)
		for _, token := range []string{"survivor", "new"} {
			require.NoError(t, c.ReleaseWait(ctx, kind, id, token))
		}
		require.NoError(t, release(ctx, id, "new"))
		require.ErrorIs(t, c.rdb.ZScore(ctx, spec.indexKey, strconv.FormatInt(id, 10)).Err(), redis.Nil)
		t.Logf("%s slot_late_refresh=false wait_late_refresh=false successor_intact=true", kind)
	}
}

func TestConcurrencyLeaseWaiterTokens(t *testing.T) {
	c, _ := newLeaseCache(t)
	checkWaiterTokens(t, c, 21)
}

func TestConcurrencyLeaseLateWrites(t *testing.T) {
	c, _ := newLeaseCache(t)
	checkLateLeases(t, c, 31)
}

func TestConcurrencyLeaseMigrationAndRecovery(t *testing.T) {
	c, r := newLeaseCache(t)
	ctx := context.Background()
	slot, wait := c.LeaseDurations()
	require.Equal(t, time.Minute, slot)
	require.Equal(t, slot, wait)
	start := time.Unix(1900000000, 950000000)
	r.SetTime(start)
	require.NoError(t, c.rdb.Set(ctx, accountWaitKey(1), 1, 20*time.Second).Err())
	ok, err := c.AcquireWait(ctx, "account", 1, 2, "a")
	require.NoError(t, err)
	require.True(t, ok)
	ok, err = c.AcquireWait(ctx, "account", 1, 2, "b")
	require.NoError(t, err)
	require.False(t, ok)
	ok, err = c.AcquireAccountSlot(ctx, 1, 1, "a")
	require.NoError(t, err)
	require.True(t, ok)
	require.NoError(t, c.CleanupStaleProcessSlots(ctx, "different-owner"))
	require.Equal(t, 20*time.Second, c.rdb.TTL(ctx, accountWaitKey(1)).Val())
	loads, err := c.GetAccountsLoadBatch(ctx, []service.AccountWithConcurrency{{ID: 1, MaxConcurrency: 3}})
	require.NoError(t, err)
	require.Equal(t, 100, loads[1].LoadRate)
	require.Equal(t, 2, loads[1].WaitingCount)
	// Simulate stale cleanup input, followed by a successful heartbeat.
	r.SetTime(start.Add(59*time.Second + 200*time.Millisecond))
	r.FastForward(59*time.Second + 200*time.Millisecond)
	ok, err = c.RefreshSlot(ctx, "account", 1, "a")
	require.NoError(t, err)
	require.True(t, ok, "must not expire in the first fraction of the final second")
	ok, err = c.RefreshWait(ctx, "account", 1, "a")
	require.NoError(t, err)
	require.True(t, ok)
	_, err = c.batch(ctx, accountSlotIndex, []int64{1}, true)
	require.NoError(t, err)
	require.Greater(t, c.rdb.ZScore(ctx, accountActiveIndexKey, "1").Val(), float64(start.Unix()+110))
	n, err := c.GetAccountWaitingCount(ctx, 1)
	require.NoError(t, err)
	require.Equal(t, 1, n)
	r.SetTime(start.Add(121 * time.Second))
	r.FastForward(62 * time.Second)
	require.NoError(t, c.CleanupExpiredAccountSlotKeys(ctx))
	require.ErrorIs(t, c.rdb.ZScore(ctx, accountActiveIndexKey, "1").Err(), redis.Nil)
}

func TestConcurrencyLeaseLiveAndStats(t *testing.T) {
	c, r := newLeaseCache(t)
	ctx := t.Context()
	start := time.Unix(1900000000, 0)
	r.SetTime(start)
	require.NoError(t, c.TrackAPIKeySlot(ctx, 3, "stats"))
	ok, err := c.RefreshSlot(ctx, "api_key", 3, "stats")
	require.NoError(t, err)
	require.True(t, ok)
	require.NoError(t, c.ReleaseAPIKeySlot(ctx, 3, "stats"))
	ok, err = c.RefreshSlot(ctx, "api_key", 3, "stats")
	require.NoError(t, err)
	require.False(t, ok)
	ok, err = c.AcquireUserSlot(ctx, 2, 1, "regular")
	require.NoError(t, err)
	require.True(t, ok)
	r.SetTime(start.Add(61 * time.Second))
	ok, err = c.AcquireLiveLease(ctx, 1, 1, 2, 1, 3, "live", false)
	require.NoError(t, err)
	require.True(t, ok, "expired ordinary slots cannot block a live lease")
	ok, err = c.AcquireLiveLease(ctx, 1, 1, 2, 1, 3, "other", true)
	require.NoError(t, err)
	require.False(t, ok, "a non-existent regular slot grants no replacement allowance")
	require.NoError(t, c.rdb.ZRem(ctx, liveAPIKeySlotKey(3), "live").Err())
	ok, err = c.RefreshLiveLease(ctx, 1, 2, 3, "live")
	require.NoError(t, err)
	require.False(t, ok)
	ok, err = c.AcquireLiveLease(ctx, 1, 1, 2, 1, 3, "live", false)
	require.NoError(t, err)
	require.False(t, ok, "partial ownership is not a successful acquisition")
}

func TestConcurrencyLeaseColdBatchLoad(t *testing.T) {
	c, _ := newLeaseCache(t)
	ctx := t.Context()
	// No EVAL before this call. A first pipelined EVALSHA must recover NOSCRIPT.
	users := []service.UserWithConcurrency{{ID: 1, MaxConcurrency: 2}}
	loads, err := c.GetUsersLoadBatch(ctx, users)
	require.NoError(t, err)
	require.Zero(t, loads[1].LoadRate)
	ok, err := c.AcquireWait(ctx, "user", 1, 1, "token")
	require.NoError(t, err)
	require.True(t, ok)
	loads, err = c.GetUsersLoadBatch(ctx, users)
	require.NoError(t, err)
	require.Equal(t, 50, loads[1].LoadRate)
}

func TestConcurrencyLeaseWSIngressHandoff(t *testing.T) {
	c, r := newLeaseCache(t)
	ctx := t.Context()
	start := time.Unix(1900000000, 0)
	r.SetTime(start)
	ok, err := c.AcquireOpenAIWSIngressLease(ctx, 1, 1, "old")
	require.NoError(t, err)
	require.True(t, ok)
	r.SetTime(start.Add(40 * time.Second))
	ok, err = c.RefreshOpenAIWSIngressLease(ctx, 1, "old")
	require.NoError(t, err)
	require.True(t, ok)
	r.SetTime(start.Add(65 * time.Second))
	ok, err = c.AcquireOpenAIWSIngressLease(ctx, 1, 1, "new")
	require.NoError(t, err)
	require.False(t, ok)
	r.SetTime(start.Add(101 * time.Second))
	ok, err = c.AcquireOpenAIWSIngressLease(ctx, 1, 1, "new")
	require.NoError(t, err)
	require.True(t, ok)
	require.NoError(t, c.ReleaseOpenAIWSIngressLease(ctx, 1, "old"))
	ok, err = c.RefreshOpenAIWSIngressLease(ctx, 1, "old")
	require.NoError(t, err)
	require.False(t, ok)
	require.Equal(t, []string{"new"}, c.rdb.ZRange(ctx, openAIWSIngressLeaseKey(1), 0, -1).Val())
}
