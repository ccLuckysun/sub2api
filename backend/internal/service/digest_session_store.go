package service

import (
	"context"
	"strconv"
	"strings"
	"time"
)

// digestSessionTTL 摘要会话默认 TTL
const digestSessionTTL = 5 * time.Minute

// DigestSessionCache is an optional GatewayCache capability. The session ID
// is a UUID for gateway stickiness or a prompt_cache_key for Messages.
// A successful read with an empty matched chain is an authoritative miss.
type DigestSessionCache interface {
	SetDigestSession(ctx context.Context, namespace, chain, oldChain, sessionID string, accountID int64, ttl time.Duration) error
	FindDigestSession(ctx context.Context, namespace, chain string) (sessionID string, accountID int64, matchedChain string, ttl time.Duration, err error)
}

// sessionEntry stores the UUID or compat prompt cache key in the local fallback.
type sessionEntry struct {
	uuid      string
	accountID int64
	expiresAt time.Time
}

func (e *sessionEntry) sessionExpiresAt() time.Time { return e.expiresAt }
func (e *sessionEntry) sessionCost() int            { return len(e.uuid) }
func (e *sessionEntry) cloneSessionValue() sessionMemoryValue {
	cloned := *e
	cloned.uuid = strings.Clone(e.uuid)
	return &cloned
}

// DigestSessionStore 摘要会话存储（共享缓存可选，本地有界 TTL 缓存降级）
// key: "{groupID}:{prefixHash}|{digestChain}" → *sessionEntry
type DigestSessionStore struct {
	cache  sessionMemoryCache
	shared DigestSessionCache
	ttl    time.Duration
}

// NewDigestSessionStore 创建内存摘要会话存储
func NewDigestSessionStore() *DigestSessionStore {
	return &DigestSessionStore{
		ttl: digestSessionTTL,
	}
}

func (s *DigestSessionStore) Close() { s.cache.Close() }

// Called during gateway construction, before the store serves requests.
func (s *DigestSessionStore) setCache(cache GatewayCache) {
	s.shared, _ = cache.(DigestSessionCache)
}

// Save 保存摘要会话。oldDigestChain 为 Find 返回的 matchedChain，用于删旧 key。
func (s *DigestSessionStore) Save(groupID int64, prefixHash, digestChain, uuid string, accountID int64, oldDigestChain string) {
	if digestChain == "" {
		return
	}
	ns := buildNS(groupID, prefixHash)
	ttl := s.ttl
	if ttl <= 0 {
		ttl = digestSessionTTL
	}
	saveDigestSession(&s.cache, s.shared, ns, digestChain, oldDigestChain, uuid, accountID, ttl)
}

func saveDigestSession(local *sessionMemoryCache, shared DigestSessionCache, ns, digestChain, oldDigestChain, sessionID string, accountID int64, ttl time.Duration) {
	local.mu.Lock()
	local.storeLocked(ns+digestChain, &sessionEntry{uuid: sessionID, accountID: accountID, expiresAt: time.Now().Add(ttl)})
	if oldDigestChain != "" && oldDigestChain != digestChain {
		if old := local.entries[ns+oldDigestChain]; old != nil {
			if entry, ok := old.Value.(*sessionMemoryEntry).value.(*sessionEntry); ok && entry.uuid == sessionID && entry.accountID == accountID {
				local.removeLocked(old)
			}
		}
	}
	local.mu.Unlock()
	if shared != nil {
		ctx, cancel := withOpenAIWSStateStoreRedisTimeout(context.Background(), openAITurnStateRedisTimeout)
		defer cancel()
		_ = shared.SetDigestSession(ctx, ns, digestChain, oldDigestChain, sessionID, accountID, ttl)
	}
}

// Find 查找摘要会话，在消息边界上返回最长匹配及对应 matchedChain。
func (s *DigestSessionStore) Find(groupID int64, prefixHash, digestChain string) (uuid string, accountID int64, matchedChain string, found bool) {
	if digestChain == "" {
		return "", 0, "", false
	}
	return findDigestSession(&s.cache, s.shared, buildNS(groupID, prefixHash), digestChain)
}

func findDigestSession(local *sessionMemoryCache, shared DigestSessionCache, ns, digestChain string) (string, int64, string, bool) {
	if shared != nil && !local.digestReadBackoff.paused() {
		refresh := local.prepareDigestRefresh(ns, digestChain)
		ctx, cancel := withOpenAIWSStateStoreRedisTimeout(context.Background(), openAITurnStateRedisTimeout)
		defer cancel()
		start := time.Now()
		id, accountID, matched, ttl, err := shared.FindDigestSession(ctx, ns, digestChain)
		local.digestReadBackoff.observe(ctx, err)
		if err == nil {
			refresh(matched, &sessionEntry{uuid: id, accountID: accountID, expiresAt: start.Add(ttl)})
			return id, accountID, matched, matched != ""
		}
	}
	if val, chain, ok := local.longestDigestPrefix(ns, digestChain); ok {
		if e, ok := val.(*sessionEntry); ok {
			return e.uuid, e.accountID, chain, true
		}
	}
	return "", 0, "", false
}

// buildNS 构建 namespace 前缀
func buildNS(groupID int64, prefixHash string) string {
	return strconv.FormatInt(groupID, 10) + ":" + prefixHash + "|"
}
