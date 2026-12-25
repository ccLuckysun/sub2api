//go:build unit

package repository

import (
	"context"
	"slices"
	"sync"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/stretchr/testify/require"
)

func TestSharedRuntimeBlockAndOAuth429Competition(t *testing.T) {
	mr, a, b := sharedDigestCaches(t)
	ctx := t.Context()
	const id int64 = 87654321
	const n = 12
	now := time.Now().Truncate(time.Millisecond)
	var wg sync.WaitGroup
	var errs [n]error
	var counts [n]int64
	var starts [n]time.Time
	for i := range n {
		wg.Go(func() {
			cache := []*gatewayCache{a, b}[i%2]
			at := now.Add(time.Duration(i) * time.Second)
			if _, errs[i] = cache.ExtendOpenAIAccountBlock(ctx, id, at.Add(time.Minute)); errs[i] != nil {
				return
			}
			if starts[i], errs[i] = cache.OpenAIOAuth429RetryStart(ctx, id, at, 2*time.Minute, 8*time.Second); errs[i] != nil {
				return
			}
			counts[i], _, errs[i] = cache.IncrementOpenAIOAuth429(ctx, 10*time.Second)
		})
	}
	wg.Wait()
	slices.Sort(counts[:])
	for i := range n {
		require.NoError(t, errs[i])
		require.Equal(t, int64(i+1), counts[i])
		require.Equal(t, starts[0], starts[i])
	}
	block, err := b.GetOpenAIAccountBlock(ctx, id)
	require.NoError(t, err)
	require.Equal(t, now.Add(time.Minute+(n-1)*time.Second), block.Until)
	require.NotEmpty(t, block.Version)
	require.Equal(t, 2*time.Minute, mr.TTL(openAIAccountKey("oauth429-retry", id)))
	mr.FastForward(9 * time.Second)
	count, ttl, err := a.IncrementOpenAIOAuth429(ctx, 10*time.Second)
	require.NoError(t, err)
	require.Equal(t, int64(n+1), count)
	require.Equal(t, time.Second, ttl, "increments must not slide the window")
	mr.FastForward(time.Second)
	count, ttl, err = b.IncrementOpenAIOAuth429(ctx, 10*time.Second)
	require.NoError(t, err)
	require.Equal(t, int64(1), count)
	require.Equal(t, 10*time.Second, ttl)
	for _, key := range mr.Keys() {
		require.Regexp(t, "^openai:[a-z0-9-]+:[0-9a-f]{64}$", key)
	}
	_, err = a.ExtendOpenAIAccountBlock(ctx, id, block.Until)
	require.NoError(t, err)
	cleared, err := b.ClearOpenAIAccountBlock(ctx, id, block.Version)
	require.NoError(t, err)
	require.False(t, cleared, "even an equal deadline must invalidate a stale recovery")
	cleared, err = b.ClearOpenAIAccountBlock(ctx, id, "")
	require.NoError(t, err)
	require.True(t, cleared)
	require.Equal(t, []string{openAITurnKey("oauth429-storm", "global")}, mr.Keys())
}

func TestSharedRuntimeModelTransientAndProxyStreamCompetition(t *testing.T) {
	mr, a, b := sharedDigestCaches(t)
	ctx := t.Context()
	const model = "private-model"
	now := time.Now().Truncate(time.Millisecond)
	const n = 12
	mf := &service.OpenAIModelFailure{At: now, StreakTTL: 30 * time.Minute, ShortCooldown: 10 * time.Second, LongCooldown: 45 * time.Second}
	pf := &service.OpenAIProxyFailure{At: now, Threshold: 5, Window: time.Minute, Quarantine: 10 * time.Minute}
	var wg sync.WaitGroup
	var errs [n]error
	var modelCounts [n]int
	var trips [n]bool
	for i := range n {
		wg.Go(func() {
			cache := []*gatewayCache{a, b}[i%2]
			state, err := cache.OpenAIModelTransient(ctx, 1, model, mf)
			if err != nil {
				errs[i] = err
				return
			}
			modelCounts[i] = state.Failures
			v, err := cache.OpenAIProxyStream(ctx, 1, 2, pf)
			trips[i], errs[i] = v.Tripped, err
		})
	}
	wg.Wait()
	slices.Sort(modelCounts[:])
	tripped := 0
	for i := range n {
		require.NoError(t, errs[i])
		require.Equal(t, i+1, modelCounts[i])
		if trips[i] {
			tripped++
		}
	}
	require.Equal(t, 1, tripped)
	require.Len(t, mr.Keys(), 3)
	require.Equal(t, 10*time.Minute, mr.TTL(activeProxyQuarantinesKey))
	require.Equal(t, 30*time.Minute, mr.TTL(openAIModelTransientKey(1, model)))
	require.Equal(t, 10*time.Minute, mr.TTL(openAIProxyCircuitKey(1, 2)))
	for _, key := range mr.Keys() {
		require.NotContains(t, key, model)
	}
	mr.FastForward(time.Minute)
	v, err := a.OpenAIProxyStream(ctx, 1, 2, pf)
	require.NoError(t, err)
	require.False(t, v.Tripped)
	require.Equal(t, 5, v.Failures)
	require.Equal(t, 9*time.Minute, mr.TTL(openAIProxyCircuitKey(1, 2)))
	mr.FastForward(9 * time.Minute)
	v, err = b.OpenAIProxyStream(ctx, 1, 2, nil)
	require.NoError(t, err)
	require.Zero(t, v)
	v, err = a.OpenAIModelTransient(ctx, 1, model, nil)
	require.NoError(t, err)
	require.Equal(t, n, v.Failures)
	require.Equal(t, now.Add(45*time.Second), v.BlockUntil)
	mr.FastForward(20 * time.Minute)
	require.Empty(t, mr.Keys())
}

func TestSharedRuntimeExpiredDeadline(t *testing.T) {
	mr, a, _ := sharedDigestCaches(t)
	ctx, cancel := context.WithDeadline(t.Context(), time.Now().Add(-time.Second))
	defer cancel()
	_, err := a.ExtendOpenAIAccountBlock(ctx, 1, time.Now().Add(time.Minute))
	require.ErrorIs(t, err, context.DeadlineExceeded)
	_, err = a.OpenAIOAuth429RetryStart(ctx, 1, time.Now(), 2*time.Minute, time.Second)
	require.ErrorIs(t, err, context.DeadlineExceeded)
	_, _, err = a.IncrementOpenAIOAuth429(ctx, 10*time.Second)
	require.ErrorIs(t, err, context.DeadlineExceeded)
	_, err = a.OpenAIModelTransient(ctx, 1, "m", nil)
	require.ErrorIs(t, err, context.DeadlineExceeded)
	require.ErrorIs(t, a.SetOpenAIWSFallback(ctx, 1, time.Now(), time.Minute), context.DeadlineExceeded)
	_, err = a.OpenAIProxyStream(ctx, 1, 2, nil)
	require.ErrorIs(t, err, context.DeadlineExceeded)
	require.Empty(t, mr.Keys())
}

func TestSharedModelTransientClockRollback(t *testing.T) {
	mr, a, b := sharedDigestCaches(t)
	now := time.Now().Truncate(time.Millisecond)
	failure := &service.OpenAIModelFailure{At: now, StreakTTL: 30 * time.Minute, ShortCooldown: 10 * time.Second, LongCooldown: 45 * time.Second}
	for i := 1; i <= 3; i++ {
		v, err := a.OpenAIModelTransient(t.Context(), 7, "m", failure)
		require.NoError(t, err)
		require.Equal(t, i, v.Failures)
	}
	failure.At = now.Add(-time.Second)
	v, err := b.OpenAIModelTransient(t.Context(), 7, "m", failure)
	require.NoError(t, err)
	require.Equal(t, 1, v.Failures)
	require.True(t, v.BlockUntil.IsZero())
	require.Equal(t, failure.At, v.LastFailure)
	require.Equal(t, 30*time.Minute, mr.TTL(openAIModelTransientKey(7, "m")))
	snapshot, err := a.OpenAIModelTransient(t.Context(), 7, "m", nil)
	require.NoError(t, err)
	require.Equal(t, v, snapshot)
}

func TestSharedProxyStreamQuarantineIndex(t *testing.T) {
	mr, a, b := sharedDigestCaches(t)
	now := time.Now()
	mr.SetTime(now)
	check := func(want int) {
		t.Helper()
		got, err := b.ActiveOpenAIProxyQuarantines(t.Context())
		require.NoError(t, err)
		require.Equal(t, want, got)
	}
	check(0)
	for i, ttl := range []time.Duration{time.Minute, 10 * time.Second} {
		_, err := a.OpenAIProxyStream(t.Context(), int64(i+1), 7, &service.OpenAIProxyFailure{At: now, Threshold: 1, Window: time.Minute, Quarantine: ttl})
		require.NoError(t, err)
	}
	check(2)
	require.Equal(t, time.Minute, mr.TTL(activeProxyQuarantinesKey))
	mr.SetTime(now.Add(10 * time.Second))
	mr.FastForward(10 * time.Second)
	check(1)
	require.NoError(t, a.DeleteOpenAIProxyStream(t.Context(), 1, 7))
	check(0)
	require.Empty(t, mr.Keys())
}
