//go:build unit

package service

import (
	"context"
	"errors"
	"net/http"
	"testing"
	"testing/synctest"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/alicebob/miniredis/v2"
	"github.com/stretchr/testify/require"
)

func CheckSharedOpenAIRuntime(t *testing.T, mr *miniredis.Miniredis, first, second GatewayCache) {
	a, b := &OpenAIGatewayService{cache: first}, &OpenAIGatewayService{cache: second}
	ctx := t.Context()
	oauth := &Account{ID: 42, Platform: PlatformOpenAI, Type: AccountTypeOAuth}
	api := &Account{ID: 77, Platform: PlatformOpenAI, Type: AccountTypeAPIKey}
	t.Run("RuntimeBlock", func(t *testing.T) {
		defer mr.FlushAll()
		until := time.Now().Add(5 * time.Minute).Truncate(time.Millisecond)
		a.BlockAccountScheduling(oauth, until, "long")
		stale := b.peekOpenAIAccountRuntimeBlock(oauth)
		require.True(t, stale.blocked)
		require.Equal(t, until, stale.until)
		a.BlockAccountScheduling(oauth, time.Now().Add(time.Minute), "short")
		b.clearOpenAIAccountRuntimeBlockIfUnchanged(oauth.ID, stale)
		require.Equal(t, until, b.peekOpenAIAccountRuntimeBlock(oauth).until)
		oauth.RateLimitResetAt = &until
		require.True(t, b.isOpenAIAccountRequestRuntimeBlocked(oauth, ""))
		oauth.RateLimitResetAt = nil
		require.False(t, b.isOpenAIAccountRequestRuntimeBlocked(oauth, ""))
		require.Empty(t, mr.Keys(), "persisted recovery clears Redis")
		require.False(t, a.isOpenAIAccountRuntimeBlocked(oauth))
		require.True(t, a.openAIOAuth429RetryWindowActive(oauth))
		a.BlockAccountScheduling(oauth, until, "explicit recovery")
		b.ClearAccountSchedulingBlock(oauth.ID)
		require.Empty(t, mr.Keys())
		require.True(t, a.openAIOAuth429RetryDeadline(oauth).IsZero())
		a.BlockAccountScheduling(oauth, time.Time{}, "bridge")
		require.True(t, b.isOpenAIAccountRuntimeBlocked(oauth))
		mr.FastForward(openAIStopSchedulingBridgeCooldown)
		require.False(t, a.isOpenAIAccountRuntimeBlocked(oauth))
		require.False(t, b.isOpenAIAccountRuntimeBlocked(oauth))
	})
	t.Run("OAuth429Retry", func(t *testing.T) {
		defer mr.FlushAll()
		require.True(t, a.ShouldRetryOpenAIOAuth429(oauth, nil, nil))
		deadline := b.openAIOAuth429RetryDeadline(oauth)
		require.WithinDuration(t, time.Now().Add(2*time.Minute), deadline, time.Second)
		mr.FastForward(119 * time.Second)
		require.True(t, b.openAIOAuth429RetryWindowActive(oauth))
		require.Equal(t, deadline, b.openAIOAuth429RetryDeadline(oauth))
		mr.FastForward(time.Second)
		require.True(t, b.openAIOAuth429RetryDeadline(oauth).IsZero())
		// The last retry may finish just after the window, even on a cold node.
		cold := &OpenAIGatewayService{cache: second}
		cold.markOpenAIOAuth429RateLimited(ctx, oauth, nil, nil)
		require.True(t, a.isOpenAIAccountRuntimeBlocked(oauth))
		require.False(t, b.ShouldRetryOpenAIOAuth429(oauth, nil, nil))
		b.ClearAccountSchedulingBlock(oauth.ID)
		require.True(t, a.openAIOAuth429RetryWindowActive(oauth))
		b.ReportOpenAIAccountScheduleResult(oauth, "", true, nil)
		require.True(t, a.openAIOAuth429RetryDeadline(oauth).IsZero())
		require.False(t, a.ShouldRetryOpenAIOAuth429(oauth, nil, []byte(`{"error":{"code":"usage_limit_reached"}}`)))
	})
	t.Run("OAuth429Storm", func(t *testing.T) {
		defer mr.FlushAll()
		a.recordOpenAIOAuth429()
		mr.FastForward(9 * time.Second)
		b.recordOpenAIOAuth429()
		require.Equal(t, int64(2), b.openaiOAuth429WindowCount.Load())
		mr.FastForward(time.Second)
		a.recordOpenAIOAuth429()
		require.Equal(t, int64(1), a.openaiOAuth429WindowCount.Load())
		fail := &UpstreamFailoverError{StatusCode: http.StatusTooManyRequests}
		require.False(t, a.ShouldStopOpenAIOAuth429Failover(oauth, fail, 2, nil))
		require.True(t, a.ShouldStopOpenAIOAuth429Failover(oauth, fail, 3, nil))
		fail.streamUsageLimitReached = true
		require.False(t, a.ShouldStopOpenAIOAuth429Failover(oauth, fail, 3, nil))
	})
	t.Run("ModelTransient", func(t *testing.T) {
		defer mr.FlushAll()
		const model = "gpt-5.5"
		now := time.Now()
		require.Equal(t, 1, a.recordOpenAIAccountModelTransientFailure(api, " GPT-5.5 ", now).FailureStreak)
		require.Equal(t, 10*time.Second, b.recordOpenAIAccountModelTransientFailure(api, model, now).Cooldown)
		require.True(t, a.isOpenAIAccountModelRuntimeBlocked(api, model))
		require.False(t, a.isOpenAIAccountModelRuntimeBlocked(api, "gpt-5.4"))
		require.Equal(t, 45*time.Second, a.recordOpenAIAccountModelTransientFailure(api, model, now).Cooldown)
		require.True(t, b.isOpenAIAccountModelRuntimeBlocked(api, model))
		b.ReportOpenAIAccountScheduleResult(api, model, true, nil)
		require.Empty(t, mr.Keys())
		require.False(t, a.isOpenAIAccountModelRuntimeBlocked(api, model))
		require.Equal(t, 1, a.recordOpenAIAccountModelTransientFailure(api, model, now).FailureStreak)
		mr.FastForward(30 * time.Minute)
		require.Equal(t, 1, b.recordOpenAIAccountModelTransientFailure(api, model, now).FailureStreak)
	})
	t.Run("WSFallback", func(t *testing.T) {
		defer mr.FlushAll()
		a.markOpenAIWSFallbackCooling(api.ID, "upgrade")
		require.True(t, b.isOpenAIWSFallbackCooling(api.ID))
		require.False(t, b.isOpenAIWSFallbackCooling(oauth.ID))
		require.Equal(t, 30*time.Second, mr.TTL(mr.Keys()[0]))
		b.clearOpenAIWSFallbackCooling(api.ID)
		require.Empty(t, mr.Keys())
		require.False(t, a.isOpenAIWSFallbackCooling(api.ID))
		b.markOpenAIWSFallbackCooling(api.ID, "upgrade")
		mr.FastForward(30 * time.Second)
		require.False(t, b.isOpenAIWSFallbackCooling(api.ID))
	})
	t.Run("ProxyStream", func(t *testing.T) {
		defer mr.FlushAll()
		proxyID := int64(123)
		account := &Account{ID: 81, Platform: PlatformOpenAI, Type: AccountTypeOAuth, ProxyID: &proxyID, Status: StatusActive, Schedulable: true, Concurrency: 1}
		key, _ := openAIProxyStreamCircuitKeyForAccount(account)
		base := time.Now()
		a.recordOpenAIProxyStreamDisconnect(account, context.Canceled, "ignored")
		require.Empty(t, mr.Keys())
		tripped, _ := a.recordOpenAIProxyStreamFailure(key, base)
		require.False(t, tripped)
		tripped, _ = b.recordOpenAIProxyStreamFailure(key, base.Add(2*time.Second))
		require.False(t, tripped, "a burst across nodes counts once")
		tripped, _ = b.recordOpenAIProxyStreamFailure(key, base.Add(3*time.Second))
		require.True(t, tripped)
		require.True(t, a.isOpenAIProxyStreamQuarantined(ctx, account))
		require.False(t, a.isOpenAIProxyStreamQuarantined(withOpenAIProxyStreamQuarantineBypass(ctx), account))
		peer := *account
		peer.ID++
		require.False(t, a.isOpenAIProxyStreamQuarantined(ctx, &peer))
		resetOpenAIAdvancedSchedulerSettingCacheForTest()
		// All candidates are excluded before any per-proxy lookup. Even a
		// cold gateway must detect the remote quarantine for a second pass.
		unprimed := &OpenAIGatewayService{
			cache: first, accountRepo: schedulerTestOpenAIAccountRepo{accounts: []Account{*account}}, cfg: &config.Config{},
			concurrencyService: NewConcurrencyService(schedulerTestConcurrencyCache{}),
		}
		_, _, excludedErr := unprimed.SelectAccountWithScheduler(ctx, nil, "", "", "gpt-5.6-sol", map[int64]struct{}{account.ID: {}}, OpenAIUpstreamTransportAny, false)
		require.ErrorIs(t, excludedErr, ErrNoAvailableAccounts)
		require.Zero(t, unprimed.getOpenAIProxyStreamCircuit().activeBlockCount(time.Now()))
		require.Positive(t, unprimed.openaiProxyStreamFailOpenLogAt.Load())
		cold := &OpenAIGatewayService{
			cache: first, accountRepo: schedulerTestOpenAIAccountRepo{accounts: []Account{*account}}, cfg: &config.Config{},
			concurrencyService: NewConcurrencyService(schedulerTestConcurrencyCache{}),
		}
		selection, _, err := cold.SelectAccountWithScheduler(ctx, nil, "", "", "gpt-5.6-sol", nil, OpenAIUpstreamTransportAny, false)
		require.NoError(t, err)
		require.Equal(t, account.ID, selection.Account.ID)
		require.Positive(t, cold.openaiProxyStreamFailOpenLogAt.Load(), "remote quarantine should trigger the second pass on a cold node")
		require.True(t, cold.isOpenAIProxyStreamQuarantined(ctx, account), "fail-open must not clear quarantine")
		cold.clearOpenAIProxyStreamDisconnect(account)
		require.Empty(t, mr.Keys())
		require.False(t, b.isOpenAIProxyStreamQuarantined(ctx, account))
		a.recordOpenAIProxyStreamDisconnect(account, errors.New("disconnect"), "first")
		mr.FastForward(time.Minute + time.Millisecond)
		b.recordOpenAIProxyStreamDisconnect(account, errors.New("disconnect"), "outside-window")
		require.False(t, a.isOpenAIProxyStreamQuarantined(ctx, account))
	})
}

func TestSharedRuntimeSchedulerReadTimeout(t *testing.T) {
	// A single slow Redis probe must not turn into N full timeouts in
	// account selection. The second probe should immediately use local state.
	s := &OpenAIGatewayService{cache: &runtimeReadTimeoutCache{}}
	calls := 0
	read := func(ctx context.Context, _ OpenAIRuntimeCache) (bool, error) {
		calls++
		deadline, ok := ctx.Deadline()
		require.True(t, ok)
		require.LessOrEqual(t, time.Until(deadline), 500*time.Millisecond)
		<-ctx.Done()
		return false, ctx.Err()
	}
	_, ok := readOpenAIRuntime(s, read)
	require.False(t, ok)
	_, ok = readOpenAIRuntime(s, read)
	require.False(t, ok)
	require.Equal(t, 1, calls)
}

type runtimeReadTimeoutCache struct {
	stubGatewayCache
	OpenAIRuntimeCache
}

func TestSharedOpenAIRuntimeWithoutRedis(t *testing.T) {
	CheckOpenAIRuntimeFallback(t, nil)
}

func CheckOpenAIRuntimeFallback(t *testing.T, cache GatewayCache) {
	s := &OpenAIGatewayService{cache: cache}
	proxyID := int64(77)
	oauth := &Account{ID: 12, Platform: PlatformOpenAI, Type: AccountTypeOAuth}
	api := &Account{ID: 13, Platform: PlatformOpenAI, Type: AccountTypeAPIKey, ProxyID: &proxyID}
	now := time.Now()
	s.BlockAccountScheduling(oauth, now.Add(time.Minute), "429")
	require.True(t, s.isOpenAIAccountRuntimeBlocked(oauth))
	s.ClearAccountSchedulingBlock(oauth.ID)
	require.False(t, s.isOpenAIAccountRuntimeBlocked(oauth))
	require.True(t, s.openAIOAuth429RetryWindowActive(oauth))
	require.WithinDuration(t, now.Add(2*time.Minute), s.openAIOAuth429RetryDeadline(oauth), time.Second)
	s.clearOpenAIOAuth429Retry(oauth.ID)
	require.True(t, s.openAIOAuth429RetryDeadline(oauth).IsZero())
	s.recordOpenAIOAuth429()
	s.recordOpenAIOAuth429()
	require.Equal(t, int64(2), s.openaiOAuth429WindowCount.Load())
	s.recordOpenAIAccountModelTransientFailure(api, "gpt-5.5", now)
	s.recordOpenAIAccountModelTransientFailure(api, "gpt-5.5", now)
	require.True(t, s.isOpenAIAccountModelRuntimeBlocked(api, "gpt-5.5"))
	s.clearOpenAIAccountModelTransientState(api.ID, "gpt-5.5")
	require.False(t, s.isOpenAIAccountModelRuntimeBlocked(api, "gpt-5.5"))
	s.markOpenAIWSFallbackCooling(api.ID, "upgrade")
	require.True(t, s.isOpenAIWSFallbackCooling(api.ID))
	s.clearOpenAIWSFallbackCooling(api.ID)
	require.False(t, s.isOpenAIWSFallbackCooling(api.ID))
	key, _ := openAIProxyStreamCircuitKeyForAccount(api)
	s.recordOpenAIProxyStreamFailure(key, now)
	s.recordOpenAIProxyStreamFailure(key, now.Add(4*time.Second))
	require.True(t, s.isOpenAIProxyStreamQuarantined(t.Context(), api))
	require.False(t, s.isOpenAIProxyStreamQuarantined(withOpenAIProxyStreamQuarantineBypass(t.Context()), api))
	s.clearOpenAIProxyStreamDisconnect(api)
	require.False(t, s.isOpenAIProxyStreamQuarantined(t.Context(), api))
}

type failedRuntimeBlockWrite struct {
	stubGatewayCache
	OpenAIRuntimeCache
	reads int
}

func (c *failedRuntimeBlockWrite) ExtendOpenAIAccountBlock(context.Context, int64, time.Time) (OpenAIAccountBlock, error) {
	return OpenAIAccountBlock{}, context.DeadlineExceeded
}
func (c *failedRuntimeBlockWrite) GetOpenAIAccountBlock(context.Context, int64) (OpenAIAccountBlock, error) {
	c.reads++
	return OpenAIAccountBlock{}, nil
}
func (c *failedRuntimeBlockWrite) ClearOpenAIAccountBlock(context.Context, int64, string) (bool, error) {
	return true, nil
}

func TestRuntimeBlockFailedWriteSurvivesRedisMiss(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		cache := &failedRuntimeBlockWrite{}
		s := &OpenAIGatewayService{cache: cache}
		account := &Account{ID: 7, Platform: PlatformOpenAI}
		until := time.Now().Add(time.Minute)
		s.BlockAccountScheduling(account, until, "429")
		require.True(t, s.isOpenAIAccountRuntimeBlocked(account))
		require.True(t, s.isOpenAIAccountRequestRuntimeBlocked(account, ""))
		require.Equal(t, 2, cache.reads)
		time.Sleep(time.Minute)
		require.False(t, s.isOpenAIAccountRuntimeBlocked(account))
		s.BlockAccountScheduling(account, time.Now().Add(time.Minute), "429")
		require.True(t, s.isOpenAIAccountRuntimeBlocked(account))
		s.ClearAccountSchedulingBlock(account.ID)
		require.False(t, s.isOpenAIAccountRuntimeBlocked(account))
	})
}
