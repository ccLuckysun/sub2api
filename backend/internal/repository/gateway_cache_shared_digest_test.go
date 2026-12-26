package repository

import (
	"context"
	"fmt"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
	"github.com/stretchr/testify/require"
)

func sharedDigestCaches(t *testing.T) (*miniredis.Miniredis, *gatewayCache, *gatewayCache) {
	t.Helper()
	mr := miniredis.RunT(t)
	newCache := func() *gatewayCache {
		client := redis.NewClient(&redis.Options{Addr: mr.Addr()})
		t.Cleanup(func() { _ = client.Close() })
		return NewGatewayCache(client).(*gatewayCache)
	}
	return mr, newCache(), newCache()
}

func TestSharedGatewayDigestSessions(t *testing.T) {
	mr, ca, cb := sharedDigestCaches(t)
	newGateway := func(cache service.GatewayCache) *service.GatewayService {
		store := service.NewDigestSessionStore()
		t.Cleanup(store.Close)
		return service.NewGatewayService(nil, nil, nil, nil, nil, nil, nil, cache, &config.Config{},
			nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, store, nil, nil, nil, nil, nil, nil, nil)
	}
	a, b := newGateway(ca), newGateway(cb)
	ctx := t.Context()
	const ns = "tenant-prefix"
	const short, long = "u:first", "u:first-a:second"
	require.NoError(t, a.SaveAnthropicSession(ctx, 1, ns, short, "uuid1", 10, ""))
	require.NoError(t, b.SaveAnthropicSession(ctx, 1, ns, long, "uuid2", 20, ""))
	for _, key := range mr.Keys() {
		require.Regexp(t, "^openai:digest:[0-9a-f]{64}$", key)
		require.Equal(t, 5*time.Minute, mr.TTL(key))
	}
	id, account, matched, found := a.FindAnthropicSession(ctx, 1, ns, long+"-u:next")
	require.True(t, found)
	require.Equal(t, "uuid2", id)
	require.Equal(t, int64(20), account)
	require.Equal(t, long, matched)
	_, _, matched, found = b.FindAnthropicSession(ctx, 1, ns, long+"extra")
	require.True(t, found)
	require.Equal(t, short, matched, "partial messages cannot match")
	_, _, _, found = b.FindAnthropicSession(ctx, 2, ns, short)
	require.False(t, found)
	_, _, _, found = b.FindAnthropicSession(ctx, 1, "other", short)
	require.False(t, found)

	require.NoError(t, b.SaveAnthropicSession(ctx, 1, ns, long, "uuid3", 30, short))
	id, _, _, found = a.FindAnthropicSession(ctx, 1, ns, short)
	require.True(t, found, "a different session must not remove a rebound prefix")
	require.Equal(t, "uuid1", id)
	require.NoError(t, b.SaveAnthropicSession(ctx, 1, ns, long, "uuid1", 10, short))
	_, _, _, found = a.FindAnthropicSession(ctx, 1, ns, short)
	require.False(t, found, "remote deletion overrides the writer's local copy")
	require.NoError(t, a.SaveAnthropicSession(ctx, 1, ns, long, "uuid4", 40, long))
	id, _, matched, found = b.FindAnthropicSession(ctx, 1, ns, long+strings.Repeat("-u:next", 600))
	require.True(t, found)
	require.Equal(t, "uuid4", id)
	require.Equal(t, long, matched)
	mr.FastForward(5 * time.Minute)
	_, _, _, found = a.FindAnthropicSession(ctx, 1, ns, long)
	require.False(t, found)
}

func TestSharedDigestPromptKeyAndDeadline(t *testing.T) {
	mr, a, b := sharedDigestCaches(t)
	ctx := t.Context()
	const namespace = "1|2|"
	const chain = "u:first-a:second"
	require.NoError(t, a.SetDigestSession(ctx, namespace, chain, "", "prompt:key", 0, time.Minute))
	mr.FastForward(10 * time.Second)
	key, account, matched, ttl, err := b.FindDigestSession(ctx, namespace, chain+"-u:third")
	require.NoError(t, err)
	require.Equal(t, "prompt:key", key)
	require.Zero(t, account)
	require.Equal(t, chain, matched)
	require.Equal(t, 50*time.Second, ttl)

	expired, cancel := context.WithDeadline(ctx, time.Now().Add(-time.Second))
	defer cancel()
	require.ErrorIs(t, a.SetDigestSession(expired, namespace, chain, "", "other", 0, time.Minute), context.DeadlineExceeded)
	_, _, _, _, err = b.FindDigestSession(expired, namespace, chain)
	require.ErrorIs(t, err, context.DeadlineExceeded)
	require.ErrorIs(t, a.MarkOpenAIInvalidEncrypted(expired, "session", []string{"digest"}, 1, time.Minute), context.DeadlineExceeded)
	_, err = b.GetOpenAIInvalidEncrypted(expired, "session")
	require.ErrorIs(t, err, context.DeadlineExceeded)
}

func TestSharedInvalidEncryptedLineage(t *testing.T) {
	mr, ca, cb := sharedDigestCaches(t)
	a, b := service.NewOpenAIWSStateStore(ca), service.NewOpenAIWSStateStore(cb)
	const key = "private-session"
	a.MarkSessionInvalidEncryptedContent(1, key, []string{" d1 ", "", "d1"}, time.Minute)
	require.True(t, b.HasAnySessionInvalidEncryptedContent(), "a cold node must check Redis")
	require.Equal(t, map[string]struct{}{"d1": {}}, b.GetSessionInvalidEncryptedContentDigests(1, key))
	require.Nil(t, b.GetSessionInvalidEncryptedContentDigests(2, key))
	require.Nil(t, b.GetSessionInvalidEncryptedContentDigests(1, "other"))
	require.Len(t, mr.Keys(), 1)
	require.Regexp(t, "^openai:invalid-encrypted:[0-9a-f]{64}$", mr.Keys()[0])

	mr.FastForward(30 * time.Second)
	var wg sync.WaitGroup
	wg.Go(func() { a.MarkSessionInvalidEncryptedContent(1, key, []string{"d1", "d2"}, time.Minute) })
	wg.Go(func() { b.MarkSessionInvalidEncryptedContent(1, key, []string{"d3"}, time.Minute) })
	wg.Wait()
	mr.FastForward(40 * time.Second)
	want := map[string]struct{}{"d1": {}, "d2": {}, "d3": {}}
	require.Equal(t, want, a.GetSessionInvalidEncryptedContentDigests(1, key))
	require.Equal(t, want, b.GetSessionInvalidEncryptedContentDigests(1, key))
	require.Equal(t, 20*time.Second, mr.TTL(mr.Keys()[0]))
	mr.FastForward(20 * time.Second)
	require.Nil(t, a.GetSessionInvalidEncryptedContentDigests(1, key))
	require.Nil(t, b.GetSessionInvalidEncryptedContentDigests(1, key))

	mark := func(store service.OpenAIWSStateStore, prefix string) {
		items := make([]string, 400)
		for i := range items {
			items[i] = fmt.Sprintf("%s%d", prefix, i)
		}
		store.MarkSessionInvalidEncryptedContent(1, key, items, time.Minute)
	}
	wg.Go(func() { mark(a, "a") })
	wg.Go(func() { mark(b, "b") })
	wg.Wait()
	got := a.GetSessionInvalidEncryptedContentDigests(1, key)
	require.Len(t, got, 512)
	require.Equal(t, got, b.GetSessionInvalidEncryptedContentDigests(1, key))
	delete(got, "a0")
	require.NoError(t, ca.rdb.Close())
	require.Len(t, a.GetSessionInvalidEncryptedContentDigests(1, key), 512, "the fallback owns its copy")
}

func TestSharedInvalidEncryptedIndependentExpiry(t *testing.T) {
	mr, a, b := sharedDigestCaches(t)
	now := time.Unix(1700000000, 0)
	mr.SetTime(now)
	ctx := t.Context()
	const key = "1:acct:2:3"
	// A pre-upgrade instance may still own a plain set for the same key.
	legacy := openAITurnKey("invalid-encrypted", key)
	require.NoError(t, a.rdb.SAdd(ctx, legacy, "old").Err())
	mark := func(cache *gatewayCache, digest string, ttl time.Duration) {
		require.NoError(t, cache.MarkOpenAIInvalidEncrypted(ctx, key, []string{digest}, 2, ttl))
	}
	mark(a, "short", time.Minute)
	mark(b, "long", 2*time.Minute)
	mark(a, "overflow", time.Hour)
	require.Equal(t, 2*time.Minute, mr.TTL(invalidEncryptedKey(key)))
	mr.FastForward(time.Minute)
	mr.SetTime(now.Add(time.Minute))
	got, err := b.GetOpenAIInvalidEncrypted(ctx, key)
	require.NoError(t, err)
	require.Equal(t, map[string]time.Duration{"long": time.Minute}, got)
	mark(b, "new", 10*time.Second)
	mark(a, "long", 90*time.Second)
	got, err = a.GetOpenAIInvalidEncrypted(ctx, key)
	require.NoError(t, err)
	require.Equal(t, map[string]time.Duration{"long": 90 * time.Second, "new": 10 * time.Second}, got)
	require.Equal(t, 90*time.Second, mr.TTL(invalidEncryptedKey(key)))
	require.Equal(t, []string{"old"}, a.rdb.SMembers(ctx, legacy).Val())
}
