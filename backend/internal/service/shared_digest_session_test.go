package service

import (
	"context"
	"testing"
	"testing/synctest"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/stretchr/testify/require"
)

// Use the local index as a stand-in for Redis here. The repository tests
// exercise the Redis boundary search and set merge against miniredis.
type sharedDigestTestCache struct {
	*sharedTurnCache
	index sessionMemoryCache
	ttl   time.Duration
}

func newSharedDigestTestCache(t *testing.T) *sharedDigestTestCache {
	cache := &sharedDigestTestCache{sharedTurnCache: newSharedTurnCache(t)}
	t.Cleanup(cache.index.Close)
	return cache
}

func (c *sharedDigestTestCache) SetDigestSession(ctx context.Context, ns, chain, old, id string, accountID int64, ttl time.Duration) error {
	if err := c.check(ctx); err != nil {
		return err
	}
	c.ttl = ttl
	saveDigestSession(&c.index, nil, ns, chain, old, id, accountID, ttl)
	return nil
}

func (c *sharedDigestTestCache) FindDigestSession(ctx context.Context, ns, chain string) (string, int64, string, time.Duration, error) {
	id, account, matched, _ := findDigestSession(&c.index, nil, ns, chain)
	return id, account, matched, c.ttl, c.check(ctx)
}

func (c *sharedDigestTestCache) MarkOpenAIInvalidEncrypted(ctx context.Context, key string, digests []string, limit int, ttl time.Duration) error {
	return c.check(ctx)
}

func (c *sharedDigestTestCache) GetOpenAIInvalidEncrypted(ctx context.Context, key string) (map[string]time.Duration, error) {
	return nil, c.check(ctx)
}

func TestSharedCompatAnthropicDigestSessions(t *testing.T) {
	cache := newSharedDigestTestCache(t)
	cfg := &config.Config{}
	cfg.Gateway.OpenAIWS.StickyResponseIDTTLSeconds = 45
	a, b := &OpenAIGatewayService{cache: cache, cfg: cfg}, &OpenAIGatewayService{cache: cache, cfg: cfg}
	t.Cleanup(a.CloseOpenAIWSPool)
	t.Cleanup(b.CloseOpenAIWSPool)
	account := &Account{ID: 7}
	const short, long = "u:one", "u:one-a:two"
	a.bindOpenAICompatAnthropicDigestPromptCacheKey(account, 1, short, " prompt-1 ", "")
	require.Equal(t, 45*time.Second, cache.ttl)
	got, matched := b.findOpenAICompatAnthropicDigestPromptCacheKey(account, 1, long)
	require.Equal(t, "prompt-1", got)
	require.Equal(t, short, matched)
	got, _ = b.findOpenAICompatAnthropicDigestPromptCacheKey(account, 2, long)
	require.Empty(t, got)
	got, _ = b.findOpenAICompatAnthropicDigestPromptCacheKey(&Account{ID: 8}, 1, long)
	require.Empty(t, got)
	got, _ = b.findOpenAICompatAnthropicDigestPromptCacheKey(account, 1, short+"more")
	require.Empty(t, got)
	b.bindOpenAICompatAnthropicDigestPromptCacheKey(account, 1, long, "prompt-1", short)
	b.bindOpenAICompatAnthropicDigestPromptCacheKey(account, 1, long, "prompt-2", long)
	got, _ = a.findOpenAICompatAnthropicDigestPromptCacheKey(account, 1, short)
	require.Empty(t, got)
	got, matched = a.findOpenAICompatAnthropicDigestPromptCacheKey(account, 1, long+"-u:next")
	require.Equal(t, "prompt-2", got)
	require.Equal(t, long, matched)

	cache.err = context.DeadlineExceeded
	got, _ = a.findOpenAICompatAnthropicDigestPromptCacheKey(account, 1, long)
	require.Equal(t, "prompt-2", got, "successful remote reads populate the fallback")
	got, _ = a.findOpenAICompatAnthropicDigestPromptCacheKey(account, 1, short)
	require.Empty(t, got)
}

func TestSharedDigestAndEncryptedFallback(t *testing.T) {
	timeout := newSharedDigestTestCache(t)
	timeout.err = context.DeadlineExceeded
	for name, cache := range map[string]GatewayCache{"nil": nil, "unsupported": &stubGatewayCache{}, "timeout": timeout} {
		t.Run(name, func(t *testing.T) {
			store := NewDigestSessionStore()
			store.setCache(cache)
			t.Cleanup(store.Close)
			store.Save(1, "ns", "u:a", "uuid", 7, "")
			id, accountID, matched, found := store.Find(1, "ns", "u:a-a:b")
			require.True(t, found)
			require.Equal(t, "uuid", id)
			require.Equal(t, int64(7), accountID)
			require.Equal(t, "u:a", matched)

			s := &OpenAIGatewayService{cache: cache}
			t.Cleanup(s.CloseOpenAIWSPool)
			account := &Account{ID: 1}
			s.bindOpenAICompatAnthropicDigestPromptCacheKey(account, 4, "u:a", "prompt", "")
			key, matched := s.findOpenAICompatAnthropicDigestPromptCacheKey(account, 4, "u:a-a:b")
			require.Equal(t, "prompt", key)
			require.Equal(t, "u:a", matched)

			ws := NewOpenAIWSStateStore(cache)
			ws.MarkSessionInvalidEncryptedContent(1, "session", []string{"d1", "d2"}, time.Minute)
			require.True(t, ws.HasAnySessionInvalidEncryptedContent())
			require.Equal(t, map[string]struct{}{"d1": {}, "d2": {}}, ws.GetSessionInvalidEncryptedContentDigests(1, "session"))
		})
	}
}

func TestSharedDigestRefreshPreservesLocalWritesAndClearsStalePrefixes(t *testing.T) {
	store := NewDigestSessionStore()
	t.Cleanup(store.Close)
	const query = "u:a-a:b-u:c"
	ns := buildNS(1, "ns")
	store.Save(1, "ns", "u:a", "first", 1, "")
	store.Save(1, "ns", "u:a-a:b", "second", 2, "")
	refresh := store.cache.prepareDigestRefresh(ns, query)
	store.Save(1, "ns", "u:a-a:b", "new", 3, "")
	refresh("u:a-a:b", &sessionEntry{uuid: "late", expiresAt: time.Now().Add(time.Minute)})
	id, _, _, found := store.Find(1, "ns", query)
	require.True(t, found)
	require.Equal(t, "new", id)

	refresh = store.cache.prepareDigestRefresh(ns, query)
	refresh("", nil)
	_, _, _, found = store.Find(1, "ns", query)
	require.False(t, found, "a subsequent timeout must not revive any prefix absent from Redis")
}

func TestSharedDigestRefreshRejectsABA(t *testing.T) {
	const p1, p2, p3 = "u:a", "u:a-a:b", "u:a-a:b-u:c"
	for _, withPrefix := range []bool{false, true} {
		store := NewDigestSessionStore()
		t.Cleanup(store.Close)
		ns := buildNS(1, "ns")
		if withPrefix {
			store.Save(1, "ns", p1, "first", 1, "")
		}
		refresh := store.cache.prepareDigestRefresh(ns, p3)
		done := make(chan struct{})
		go func() {
			defer close(done)
			store.Save(1, "ns", p2, "other", 2, "")
			store.cache.Delete(ns + p2)
		}()
		<-done
		if withPrefix {
			refresh("", nil)
			id, _, _, ok := store.Find(1, "ns", p3)
			require.True(t, ok)
			require.Equal(t, "first", id, "stale miss cannot clear the original prefix")
		} else {
			refresh(p2, &sessionEntry{uuid: "late", expiresAt: time.Now().Add(time.Minute)})
			_, _, _, ok := store.Find(1, "ns", p3)
			require.False(t, ok, "stale hit cannot resurrect a deleted prefix")
		}
	}
}

type slowSessionReads struct {
	*sharedDigestTestCache
	digestCalls, encryptedCalls int
}

func (c *slowSessionReads) FindDigestSession(ctx context.Context, ns, chain string) (string, int64, string, time.Duration, error) {
	c.digestCalls++
	if c.digestCalls == 1 {
		<-ctx.Done()
		return "", 0, "", 0, ctx.Err()
	}
	return c.sharedDigestTestCache.FindDigestSession(ctx, ns, chain)
}
func (c *slowSessionReads) GetOpenAIInvalidEncrypted(ctx context.Context, key string) (map[string]time.Duration, error) {
	c.encryptedCalls++
	if c.encryptedCalls == 1 {
		<-ctx.Done()
		return nil, ctx.Err()
	}
	return map[string]time.Duration{"remote": time.Minute, "short": time.Second}, nil
}

func TestSharedDigestAndEncryptedReadBackoff(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		cache := &slowSessionReads{sharedDigestTestCache: newSharedDigestTestCache(t)}
		store := NewDigestSessionStore()
		store.setCache(cache)
		t.Cleanup(store.Close)
		store.Save(1, "ns", "u:a", "local", 1, "")
		for range 2 {
			id, _, _, _ := store.Find(1, "ns", "u:a")
			require.Equal(t, "local", id)
		}
		require.Equal(t, 1, cache.digestCalls)
		time.Sleep(openAITurnStateRedisTimeout)
		store.Find(1, "ns", "u:a")
		require.Equal(t, 2, cache.digestCalls)
		ws := NewOpenAIWSStateStore(cache)
		require.True(t, ws.HasAnySessionInvalidEncryptedContent())
		require.Empty(t, ws.GetSessionInvalidEncryptedContentDigests(1, "s"))
		require.False(t, ws.HasAnySessionInvalidEncryptedContent())
		ws.MarkSessionInvalidEncryptedContent(1, "s", []string{"local"}, time.Minute)
		require.True(t, ws.HasAnySessionInvalidEncryptedContent())
		require.Contains(t, ws.GetSessionInvalidEncryptedContentDigests(1, "s"), "local")
		require.Equal(t, 1, cache.encryptedCalls)
		time.Sleep(openAITurnStateRedisTimeout)
		got := ws.GetSessionInvalidEncryptedContentDigests(1, "s")
		require.Contains(t, got, "remote")
		require.Contains(t, got, "short")
		require.Equal(t, 2, cache.encryptedCalls)

		// A subsequent Redis timeout must not revive the short-lived digest.
		time.Sleep(2 * time.Second)
		cache.encryptedCalls = 0
		require.Equal(t, map[string]struct{}{"remote": {}}, ws.GetSessionInvalidEncryptedContentDigests(1, "s"))
		require.Equal(t, 1, cache.encryptedCalls)
	})
}
