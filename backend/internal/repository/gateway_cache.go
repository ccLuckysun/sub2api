package repository

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"strconv"
	"strings"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/redis/go-redis/v9"
)

const stickySessionPrefix = "sticky_session:"
const openAIResponsesSessionWindowPrefix = "openai_responses_session_window:"
const liveCallPrefix = "live:call:"

type gatewayCache struct {
	rdb *redis.Client
}

func NewGatewayCache(rdb *redis.Client) service.GatewayCache {
	return &gatewayCache{rdb: rdb}
}

// buildSessionKey 构建 session key，包含 groupID 实现分组隔离
// 格式: sticky_session:{groupID}:{sessionHash}
func buildSessionKey(groupID int64, sessionHash string) string {
	return fmt.Sprintf("%s%d:%s", stickySessionPrefix, groupID, sessionHash)
}

func buildOpenAIResponsesSessionWindowKey(groupID int64, sessionHash string) string {
	return fmt.Sprintf("%s%d:%s", openAIResponsesSessionWindowPrefix, groupID, sessionHash)
}

func (c *gatewayCache) GetSessionAccountID(ctx context.Context, groupID int64, sessionHash string) (int64, error) {
	key := buildSessionKey(groupID, sessionHash)
	accountID, err := c.rdb.Get(ctx, key).Int64()
	if err != nil {
		if errors.Is(err, redis.Nil) {
			return 0, service.ErrStickySessionNotFound
		}
		return 0, err
	}
	return accountID, nil
}

func (c *gatewayCache) SetSessionAccountID(ctx context.Context, groupID int64, sessionHash string, accountID int64, ttl time.Duration) error {
	key := buildSessionKey(groupID, sessionHash)
	return c.rdb.Set(ctx, key, accountID, ttl).Err()
}

func (c *gatewayCache) RefreshSessionTTL(ctx context.Context, groupID int64, sessionHash string, ttl time.Duration) error {
	key := buildSessionKey(groupID, sessionHash)
	return c.rdb.Expire(ctx, key, ttl).Err()
}

// DeleteSessionAccountID 删除粘性会话与账号的绑定关系。
// 当检测到绑定的账号不可用（如状态错误、禁用、不可调度等）时调用，
// 以便下次请求能够重新选择可用账号。
//
// DeleteSessionAccountID removes the sticky session binding for the given session.
// Called when the bound account becomes unavailable (e.g., error status, disabled,
// or unschedulable), allowing subsequent requests to select a new available account.
func (c *gatewayCache) DeleteSessionAccountID(ctx context.Context, groupID int64, sessionHash string) error {
	key := buildSessionKey(groupID, sessionHash)
	return c.rdb.Del(ctx, key).Err()
}

// compareAndBindStickySessionScript writes the served account unless another
// request rebound the key during the forward. ARGV[1] is the account, ARGV[2]
// the TTL in milliseconds and ARGV[3..] the accounts this request failed over
// from, which it may have written itself. A key already holding the account only
// gets its TTL refreshed; a missing key and one holding a replaceable account
// are written; any other value is left alone and 0 is returned.
var compareAndBindStickySessionScript = redis.NewScript(`
local current = redis.call('GET', KEYS[1])
if current == ARGV[1] then
  redis.call('PEXPIRE', KEYS[1], ARGV[2])
  return 1
end
if current == false then
  redis.call('SET', KEYS[1], ARGV[1], 'PX', ARGV[2])
  return 1
end
for i = 3, #ARGV do
  if current == ARGV[i] then
    redis.call('SET', KEYS[1], ARGV[1], 'PX', ARGV[2])
    return 1
  end
end
return 0
`)

func (c *gatewayCache) CompareAndBindSessionAccountID(ctx context.Context, groupID int64, sessionHash string, accountID int64, replaceableAccountIDs []int64, ttl time.Duration) (bool, error) {
	if c == nil || c.rdb == nil {
		return false, errors.New("gateway cache unavailable")
	}
	if strings.TrimSpace(sessionHash) == "" || ttl <= 0 {
		return false, errors.New("invalid sticky session bind")
	}
	// The bound values are stored as decimal strings (see SetSessionAccountID).
	args := make([]any, 0, 2+len(replaceableAccountIDs))
	args = append(args, strconv.FormatInt(accountID, 10), ttl.Milliseconds())
	for _, replaceableAccountID := range replaceableAccountIDs {
		args = append(args, strconv.FormatInt(replaceableAccountID, 10))
	}
	n, err := compareAndBindStickySessionScript.Run(
		ctx,
		c.rdb,
		[]string{buildSessionKey(groupID, sessionHash)},
		args...,
	).Int()
	return n == 1, err
}

// compareAndRollbackStickySessionScript atomically reverts a tentative sticky
// binding when a request fails before serving the session. ARGV[1] is the
// expected tentative account ID, ARGV[2] is the account ID to restore ("0" to
// delete the key), and ARGV[3] is the fallback TTL in milliseconds when
// restoring a key without a positive PTTL.
var compareAndRollbackStickySessionScript = redis.NewScript(`
local current = redis.call('GET', KEYS[1])
if current ~= ARGV[1] then
  return 0
end
if ARGV[2] == '0' then
  redis.call('DEL', KEYS[1])
  return 1
end
local pttl = redis.call('PTTL', KEYS[1])
if pttl <= 0 then
  pttl = tonumber(ARGV[3])
end
redis.call('SET', KEYS[1], ARGV[2], 'PX', pttl)
return 1
`)

func (c *gatewayCache) CompareAndRollbackSessionAccountID(ctx context.Context, groupID int64, sessionHash string, expectedAccountID int64, restoreAccountID int64, fallbackTTL time.Duration) (bool, error) {
	if c == nil || c.rdb == nil {
		return false, errors.New("gateway cache unavailable")
	}
	if strings.TrimSpace(sessionHash) == "" || expectedAccountID <= 0 || fallbackTTL.Milliseconds() <= 0 {
		return false, errors.New("invalid sticky session rollback")
	}
	restoreVal := "0"
	if restoreAccountID > 0 {
		restoreVal = strconv.FormatInt(restoreAccountID, 10)
	}
	n, err := compareAndRollbackStickySessionScript.Run(
		ctx,
		c.rdb,
		[]string{buildSessionKey(groupID, sessionHash)},
		strconv.FormatInt(expectedAccountID, 10),
		restoreVal,
		fallbackTTL.Milliseconds(),
	).Int()
	return n == 1, err
}

var claimOpenAIResponsesSessionWindowScript = redis.NewScript(`
local previous = redis.call('GET', KEYS[1])
redis.call('SET', KEYS[1], ARGV[1], 'PX', ARGV[2])
return previous
`)

var compareAndRefreshOpenAIResponsesSessionWindowScript = redis.NewScript(`
local current = redis.call('GET', KEYS[1])
if current == false or current ~= ARGV[1] then
  return 0
end
redis.call('PEXPIRE', KEYS[1], ARGV[2])
return 1
`)

var compareAndDeleteOpenAIResponsesSessionWindowScript = redis.NewScript(`
local current = redis.call('GET', KEYS[1])
if current == false or current ~= ARGV[1] then
  return 0
end
redis.call('DEL', KEYS[1])
return 1
`)

func (c *gatewayCache) ClaimOpenAIResponsesSessionWindow(ctx context.Context, groupID int64, sessionHash string, owner []byte, ttl time.Duration) ([]byte, error) {
	if c == nil || c.rdb == nil {
		return nil, errors.New("gateway cache unavailable")
	}
	if len(owner) == 0 || strings.TrimSpace(sessionHash) == "" || ttl <= 0 {
		return nil, errors.New("invalid OpenAI Responses session-window claim")
	}
	result, err := claimOpenAIResponsesSessionWindowScript.Run(
		ctx,
		c.rdb,
		[]string{buildOpenAIResponsesSessionWindowKey(groupID, sessionHash)},
		owner,
		ttl.Milliseconds(),
	).Result()
	if errors.Is(err, redis.Nil) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	switch value := result.(type) {
	case nil:
		return nil, nil
	case string:
		return []byte(value), nil
	case []byte:
		return append([]byte(nil), value...), nil
	default:
		return nil, fmt.Errorf("unexpected OpenAI Responses session-window claim result %T", result)
	}
}

func (c *gatewayCache) CompareAndRefreshOpenAIResponsesSessionWindow(ctx context.Context, groupID int64, sessionHash string, expected []byte, ttl time.Duration) (bool, error) {
	if c == nil || c.rdb == nil {
		return false, errors.New("gateway cache unavailable")
	}
	if len(expected) == 0 || strings.TrimSpace(sessionHash) == "" || ttl <= 0 {
		return false, errors.New("invalid OpenAI Responses session-window refresh")
	}
	n, err := compareAndRefreshOpenAIResponsesSessionWindowScript.Run(
		ctx,
		c.rdb,
		[]string{buildOpenAIResponsesSessionWindowKey(groupID, sessionHash)},
		expected,
		ttl.Milliseconds(),
	).Int()
	return n == 1, err
}

func (c *gatewayCache) CompareAndDeleteOpenAIResponsesSessionWindow(ctx context.Context, groupID int64, sessionHash string, expected []byte) (bool, error) {
	if c == nil || c.rdb == nil {
		return false, errors.New("gateway cache unavailable")
	}
	if len(expected) == 0 || strings.TrimSpace(sessionHash) == "" {
		return false, errors.New("invalid OpenAI Responses session-window delete")
	}
	n, err := compareAndDeleteOpenAIResponsesSessionWindowScript.Run(
		ctx,
		c.rdb,
		[]string{buildOpenAIResponsesSessionWindowKey(groupID, sessionHash)},
		expected,
	).Int()
	return n == 1, err
}

var _ service.OpenAIWSSessionPreemptionCache = (*gatewayCache)(nil)
var _ service.GatewayStickySessionCompareCache = (*gatewayCache)(nil)
var _ service.GatewayStickySessionRollbackCache = (*gatewayCache)(nil)

var _ service.OpenAICompatSessionCache = (*gatewayCache)(nil)
var _ service.OpenAICodexTurnStateCache = (*gatewayCache)(nil)
var _ service.OpenAIWSTurnStateCache = (*gatewayCache)(nil)
var _ service.DigestSessionCache = (*gatewayCache)(nil)
var _ service.OpenAIInvalidEncryptedCache = (*gatewayCache)(nil)
var _ service.OpenAIRuntimeCache = (*gatewayCache)(nil)

// Session seeds may contain raw client identifiers and prompt cache keys.
func openAITurnKey(namespace, seed string) string {
	sum := sha256.Sum256([]byte(seed))
	return openAITurnDigestKey(namespace, sum[:])
}

func openAITurnDigestKey(namespace string, sum []byte) string {
	return "openai:" + namespace + ":" + hex.EncodeToString(sum)
}

// go-redis can ignore context deadlines for socket I/O. Bound those waits
// as well, without changing the shared client's timeouts for other callers.
func (c *gatewayCache) openAITurnClient(ctx context.Context) (*redis.Client, error) {
	if c == nil || c.rdb == nil {
		return nil, errors.New("gateway cache unavailable")
	}
	if deadline, ok := ctx.Deadline(); ok {
		remaining := time.Until(deadline)
		if remaining <= 0 {
			return nil, context.DeadlineExceeded
		}
		return c.rdb.WithTimeout(remaining), nil
	}
	return c.rdb, nil
}

// Read the binding and its remaining lifetime together. A local fallback
// populated from this snapshot must not extend the original sticky TTL.
func (c *gatewayCache) openAITurnHash(ctx context.Context, key string) (map[string]string, time.Duration, error) {
	client, err := c.openAITurnClient(ctx)
	if err != nil {
		return nil, 0, err
	}
	pipe := client.TxPipeline()
	fields := pipe.HGetAll(ctx, key)
	ttl := pipe.PTTL(ctx, key)
	if _, err := pipe.Exec(ctx); err != nil {
		return nil, 0, err
	}
	return fields.Val(), ttl.Val(), nil
}

func (c *gatewayCache) setOpenAITurnHash(ctx context.Context, key string, ttl time.Duration, fields ...any) error {
	client, err := c.openAITurnClient(ctx)
	if err != nil {
		return err
	}
	pipe := client.TxPipeline()
	pipe.HSet(ctx, key, fields...)
	pipe.PExpire(ctx, key, ttl)
	_, err = pipe.Exec(ctx)
	return err
}

// A late response must never undo a concurrent disable. Update only the
// supplied fields and refresh the lifetime in the same atomic operation.
var updateOpenAICompatSessionScript = redis.NewScript(`
if ARGV[1] == '1' then
  redis.call('HSET', KEYS[1], 'continuation_disabled', '1')
  redis.call('HDEL', KEYS[1], 'response_id')
elseif ARGV[2] == '1' then
  if ARGV[3] == '' then
    redis.call('HDEL', KEYS[1], 'response_id')
  elseif redis.call('HGET', KEYS[1], 'continuation_disabled') ~= '1' then
    redis.call('HSET', KEYS[1], 'response_id', ARGV[3])
  end
end
if ARGV[4] ~= '' then
  redis.call('HSET', KEYS[1], 'turn_state', ARGV[4])
end
return redis.call('PEXPIRE', KEYS[1], ARGV[5])
`)

func (c *gatewayCache) UpdateOpenAICompatSession(ctx context.Context, key string, update service.OpenAICompatSessionUpdate, ttl time.Duration) error {
	client, err := c.openAITurnClient(ctx)
	if err != nil {
		return err
	}
	var id string
	if update.ResponseID != nil {
		id = *update.ResponseID
	}
	return updateOpenAICompatSessionScript.Run(ctx, client, []string{openAITurnKey("compat-session", key)},
		update.DisableContinuation, update.ResponseID != nil, id, update.TurnState, ttl.Milliseconds()).Err()
}

func (c *gatewayCache) GetOpenAICompatSession(ctx context.Context, key string) (service.OpenAICompatSessionState, time.Duration, error) {
	fields, ttl, err := c.openAITurnHash(ctx, openAITurnKey("compat-session", key))
	return service.OpenAICompatSessionState{
		ResponseID:           fields["response_id"],
		TurnState:            fields["turn_state"],
		ContinuationDisabled: fields["continuation_disabled"] == "1",
	}, ttl, err
}

func (c *gatewayCache) SetOpenAICodexTurnStateOrigin(ctx context.Context, seed string, accountID int64, ttl time.Duration) error {
	return c.setOpenAITurnHash(ctx, openAITurnKey("turn-origin", seed), ttl, "account_id", accountID)
}

func (c *gatewayCache) GetOpenAICodexTurnStateOrigin(ctx context.Context, seed string) (int64, time.Duration, error) {
	fields, ttl, err := c.openAITurnHash(ctx, openAITurnKey("turn-origin", seed))
	if err != nil || len(fields) == 0 {
		return 0, 0, err
	}
	id, err := strconv.ParseInt(fields["account_id"], 10, 64)
	return id, ttl, err
}

func (c *gatewayCache) SetOpenAIWSTurnState(ctx context.Context, key string, state service.OpenAIWSTurnState, ttl time.Duration) error {
	return c.setOpenAITurnHash(ctx, openAITurnKey("ws-turn", key), ttl, "account_id", state.AccountID, "turn_state", state.TurnState)
}

func (c *gatewayCache) GetOpenAIWSTurnState(ctx context.Context, key string) (service.OpenAIWSTurnState, time.Duration, error) {
	fields, ttl, err := c.openAITurnHash(ctx, openAITurnKey("ws-turn", key))
	if err != nil || len(fields) == 0 {
		return service.OpenAIWSTurnState{}, 0, err
	}
	id, err := strconv.ParseInt(fields["account_id"], 10, 64)
	return service.OpenAIWSTurnState{AccountID: id, TurnState: fields["turn_state"]}, ttl, err
}

func (c *gatewayCache) DeleteOpenAIWSTurnState(ctx context.Context, key string) error {
	client, err := c.openAITurnClient(ctx)
	if err != nil {
		return err
	}
	return client.Del(ctx, openAITurnKey("ws-turn", key)).Err()
}

// Advance only this session. Another node may already have rebound the prefix.
var advanceDigestSessionScript = redis.NewScript(`
redis.call('SET', KEYS[1], ARGV[1], 'PX', ARGV[2])
if redis.call('GET', KEYS[2]) == ARGV[1] then redis.call('DEL', KEYS[2]) end
return 1
`)

func (c *gatewayCache) SetDigestSession(ctx context.Context, namespace, chain, oldChain, sessionID string, accountID int64, ttl time.Duration) error {
	client, err := c.openAITurnClient(ctx)
	if err != nil {
		return err
	}
	seed := namespace + "\x00"
	key := openAITurnKey("digest", seed+chain)
	value := strconv.FormatInt(accountID, 10) + ":" + sessionID
	if oldChain == "" || oldChain == chain {
		return client.Set(ctx, key, value, ttl).Err()
	}
	return advanceDigestSessionScript.Run(ctx, client, []string{key, openAITurnKey("digest", seed+oldChain)}, value, max(1, ttl.Milliseconds())).Err()
}

// Probe longest first and read only the winning value and its remaining TTL.
var findDigestSessionScript = redis.NewScript(`
for i = #KEYS, 1, -1 do
  local value = redis.call('GET', KEYS[i])
  if value then
    return {tostring(i), value, tostring(redis.call('PTTL', KEYS[i]))}
  end
end
return {}
`)

func (c *gatewayCache) FindDigestSession(ctx context.Context, namespace, chain string) (string, int64, string, time.Duration, error) {
	// Match the local message boundaries. Incremental SHA-256 avoids hashing
	// the entire transcript again at each separator in a long conversation.
	type prefix struct {
		sum [sha256.Size]byte
		end int
	}
	prefixes := make([]prefix, 0, strings.Count(chain, "-")+1)
	h := sha256.New()
	h.Write([]byte(namespace + "\x00"))
	start := 0
	for end := 0; end <= len(chain); end++ {
		if end != len(chain) && chain[end] != '-' {
			continue
		}
		h.Write([]byte(chain[start:end]))
		p := prefix{end: end}
		h.Sum(p.sum[:0])
		prefixes = append(prefixes, p)
		start = end // Include the separator in the next prefix.
	}

	// Cap each Lua invocation and share one deadline across all batches.
	const batchSize = 256
	for len(prefixes) > 0 {
		client, err := c.openAITurnClient(ctx)
		if err != nil {
			return "", 0, "", 0, err
		}
		offset := max(0, len(prefixes)-batchSize)
		batch := prefixes[offset:]
		keys := make([]string, len(batch))
		for i := range batch {
			keys[i] = openAITurnDigestKey("digest", batch[i].sum[:])
		}
		result, err := findDigestSessionScript.Run(ctx, client, keys).StringSlice()
		if err != nil {
			return "", 0, "", 0, err
		}
		if len(result) == 0 {
			prefixes = prefixes[:offset]
			continue
		}
		i, err := strconv.Atoi(result[0])
		if err != nil || i < 1 || i > len(batch) || len(result) != 3 {
			return "", 0, "", 0, errors.New("invalid digest prefix result")
		}
		account, id, ok := strings.Cut(result[1], ":")
		accountID, err := strconv.ParseInt(account, 10, 64)
		if !ok || err != nil {
			return "", 0, "", 0, errors.New("invalid digest session")
		}
		ms, err := strconv.ParseInt(result[2], 10, 64)
		return id, accountID, chain[:batch[i-1].end], time.Duration(ms) * time.Millisecond, err
	}
	return "", 0, "", 0, nil
}

// Use a distinct seed so a rolling upgrade never treats an old Redis set as
// a sorted set. Old session-only entries expire under their original TTL.
func invalidEncryptedKey(key string) string {
	return openAITurnKey("invalid-encrypted", "v2:"+key)
}

// Score each digest by its deadline on the Redis clock. Reclaim expired
// slots before enforcing the cross-instance bound. A rejected insert must
// never extend the lifetime of another digest.
const invalidEncryptedClock = `
local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
`

var markInvalidEncryptedScript = redis.NewScript(invalidEncryptedClock + `
local deadline = now + tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
local size = redis.call('ZCARD', KEYS[1])
for i = 3, #ARGV do
  if size < limit or redis.call('ZSCORE', KEYS[1], ARGV[i]) then
    size = size + redis.call('ZADD', KEYS[1], deadline, ARGV[i])
  end
end
local last = redis.call('ZRANGE', KEYS[1], -1, -1, 'WITHSCORES')
if #last == 0 then return 0 end
return redis.call('PEXPIRE', KEYS[1], tonumber(last[2]) - now)
`)

var getInvalidEncryptedScript = redis.NewScript(invalidEncryptedClock + `
local live = redis.call('ZRANGEBYSCORE', KEYS[1], '(' .. now, '+inf', 'WITHSCORES')
for i = 2, #live, 2 do
  live[i] = tostring(tonumber(live[i]) - now)
end
return live
`)

func (c *gatewayCache) MarkOpenAIInvalidEncrypted(ctx context.Context, key string, digests []string, limit int, ttl time.Duration) error {
	client, err := c.openAITurnClient(ctx)
	if err != nil {
		return err
	}
	args := make([]any, 0, 2+len(digests))
	args = append(args, ttl.Milliseconds(), limit)
	for _, digest := range digests {
		args = append(args, digest)
	}
	return markInvalidEncryptedScript.Run(ctx, client, []string{invalidEncryptedKey(key)}, args...).Err()
}

func (c *gatewayCache) GetOpenAIInvalidEncrypted(ctx context.Context, key string) (map[string]time.Duration, error) {
	client, err := c.openAITurnClient(ctx)
	if err != nil {
		return nil, err
	}
	pairs, err := getInvalidEncryptedScript.Run(ctx, client, []string{invalidEncryptedKey(key)}).StringSlice()
	if err != nil || len(pairs) == 0 {
		return nil, err
	}
	if len(pairs)%2 != 0 {
		return nil, errors.New("invalid encrypted digest snapshot")
	}
	members := make(map[string]time.Duration, len(pairs)/2)
	for i := 0; i < len(pairs); i += 2 {
		ms, err := strconv.ParseInt(pairs[i+1], 10, 64)
		if err != nil {
			return nil, err
		}
		members[pairs[i]] = time.Duration(ms) * time.Millisecond
	}
	return members, nil
}

func openAIAccountKey(namespace string, id int64) string {
	return openAITurnKey(namespace, strconv.FormatInt(id, 10))
}

func (c *gatewayCache) deleteOpenAIRuntime(ctx context.Context, keys ...string) error {
	client, err := c.openAITurnClient(ctx)
	if err != nil {
		return err
	}
	return client.Del(ctx, keys...).Err()
}

// A shorter update still advances the version. A recovery based on a stale
// snapshot must not clear a later report, even with an identical deadline.
var extendOpenAIAccountBlockScript = redis.NewScript(`
local current = redis.call('HGET', KEYS[1], 'until')
if not current or tonumber(current) < tonumber(ARGV[1]) then
  current = ARGV[1]
  redis.call('HSET', KEYS[1], 'until', current)
  redis.call('PEXPIRE', KEYS[1], ARGV[2])
end
redis.call('HSET', KEYS[1], 'version', ARGV[3])
return current
`)

func (c *gatewayCache) ExtendOpenAIAccountBlock(ctx context.Context, accountID int64, until time.Time) (service.OpenAIAccountBlock, error) {
	client, err := c.openAITurnClient(ctx)
	if err != nil {
		return service.OpenAIAccountBlock{}, err
	}
	version := rand.Text()
	key := openAIAccountKey("runtime-block", accountID)
	ms, err := extendOpenAIAccountBlockScript.Run(ctx, client, []string{key}, until.UnixMilli(), max(1, time.Until(until).Milliseconds()), version).Int64()
	return service.OpenAIAccountBlock{Until: time.UnixMilli(ms), Version: version}, err
}

func (c *gatewayCache) GetOpenAIAccountBlock(ctx context.Context, accountID int64) (service.OpenAIAccountBlock, error) {
	client, err := c.openAITurnClient(ctx)
	if err != nil {
		return service.OpenAIAccountBlock{}, err
	}
	fields, err := client.HGetAll(ctx, openAIAccountKey("runtime-block", accountID)).Result()
	if err != nil || len(fields) == 0 {
		return service.OpenAIAccountBlock{}, err
	}
	ms, err := strconv.ParseInt(fields["until"], 10, 64)
	if err != nil || fields["version"] == "" {
		return service.OpenAIAccountBlock{}, errors.New("invalid account block")
	}
	return service.OpenAIAccountBlock{Until: time.UnixMilli(ms), Version: fields["version"]}, nil
}

var clearOpenAIAccountBlockScript = redis.NewScript(`
if ARGV[1] ~= '' and redis.call('HGET', KEYS[1], 'version') ~= ARGV[1] then
  return 0
end
redis.call('DEL', KEYS[1], KEYS[2], KEYS[3])
return 1
`)

func (c *gatewayCache) ClearOpenAIAccountBlock(ctx context.Context, accountID int64, version string) (bool, error) {
	client, err := c.openAITurnClient(ctx)
	if err != nil {
		return false, err
	}
	keys := []string{openAIAccountKey("runtime-block", accountID), openAIAccountKey("oauth429-retry", accountID), openAIAccountKey("oauth429-exhausted", accountID)}
	n, err := clearOpenAIAccountBlockScript.Run(ctx, client, keys, version).Int()
	return n == 1, err
}

// The retry lease lasts exactly one window. A short tail covers the final
// in-flight attempt: the first 429 just after expiry must park the account
// instead of silently granting another full window on a different node.
var claimOpenAIOAuth429RetryScript = redis.NewScript(`
local start = redis.call('GET', KEYS[1])
if start then return start end
if redis.call('EXISTS', KEYS[2]) == 1 then return ARGV[4] end
redis.call('SET', KEYS[1], ARGV[1], 'NX', 'PX', ARGV[2])
redis.call('SET', KEYS[2], '1', 'PX', ARGV[3])
return ARGV[1]
`)

func (c *gatewayCache) OpenAIOAuth429RetryStart(ctx context.Context, accountID int64, start time.Time, window, grace time.Duration) (time.Time, error) {
	client, err := c.openAITurnClient(ctx)
	if err != nil {
		return time.Time{}, err
	}
	key := openAIAccountKey("oauth429-retry", accountID)
	var ms int64
	if start.IsZero() {
		ms, err = client.Get(ctx, key).Int64()
		if errors.Is(err, redis.Nil) {
			return time.Time{}, nil
		}
	} else {
		keys := []string{key, openAIAccountKey("oauth429-exhausted", accountID)}
		ms, err = claimOpenAIOAuth429RetryScript.Run(ctx, client, keys, start.UnixMilli(), window.Milliseconds(), (window + grace).Milliseconds(), start.Add(-window).UnixMilli()).Int64()
	}
	return time.UnixMilli(ms), err
}

func (c *gatewayCache) DeleteOpenAIOAuth429Retry(ctx context.Context, accountID int64) error {
	return c.deleteOpenAIRuntime(ctx, openAIAccountKey("oauth429-retry", accountID), openAIAccountKey("oauth429-exhausted", accountID))
}

var incrementOpenAIOAuth429Script = redis.NewScript(`
local n = redis.call('INCR', KEYS[1])
if n == 1 then redis.call('PEXPIRE', KEYS[1], ARGV[1]) end
return {n, redis.call('PTTL', KEYS[1])}
`)

func (c *gatewayCache) IncrementOpenAIOAuth429(ctx context.Context, window time.Duration) (int64, time.Duration, error) {
	client, err := c.openAITurnClient(ctx)
	if err != nil {
		return 0, 0, err
	}
	v, err := incrementOpenAIOAuth429Script.Run(ctx, client, []string{openAITurnKey("oauth429-storm", "global")}, window.Milliseconds()).Int64Slice()
	if err != nil {
		return 0, 0, err
	}
	return v[0], time.Duration(v[1]) * time.Millisecond, nil
}

func (c *gatewayCache) SetOpenAIWSFallback(ctx context.Context, accountID int64, until time.Time, ttl time.Duration) error {
	client, err := c.openAITurnClient(ctx)
	if err != nil {
		return err
	}
	return client.Set(ctx, openAIAccountKey("ws-fallback", accountID), until.UnixMilli(), ttl).Err()
}

func (c *gatewayCache) GetOpenAIWSFallback(ctx context.Context, accountID int64) (time.Time, error) {
	client, err := c.openAITurnClient(ctx)
	if err != nil {
		return time.Time{}, err
	}
	ms, err := client.Get(ctx, openAIAccountKey("ws-fallback", accountID)).Int64()
	if errors.Is(err, redis.Nil) {
		return time.Time{}, nil
	}
	return time.UnixMilli(ms), err
}

func (c *gatewayCache) DeleteOpenAIWSFallback(ctx context.Context, accountID int64) error {
	return c.deleteOpenAIRuntime(ctx, openAIAccountKey("ws-fallback", accountID))
}

// Both scripts return {count, window start, last failure, block until, tripped}
// in milliseconds. Read-only probes never extend the lifetime of an entry.
var openAIModelTransientScript = redis.NewScript(`
local v = redis.call('HMGET', KEYS[1], 'streak', 'last_failure', 'block_until')
local streak, last, blocked = tonumber(v[1]) or 0, tonumber(v[2]) or 0, tonumber(v[3]) or 0
if #ARGV == 0 then return {streak, 0, last, blocked, 0} end
-- Match the local breaker on clock rollback. Success still deletes the key.
local now, ttl = tonumber(ARGV[1]), tonumber(ARGV[2])
if now < last or now - last >= ttl then streak = 0 end
streak = streak + 1
blocked = 0
if streak >= 3 then blocked = now + tonumber(ARGV[4])
elseif streak == 2 then blocked = now + tonumber(ARGV[3]) end
redis.call('HSET', KEYS[1], 'streak', streak, 'last_failure', now, 'block_until', blocked)
redis.call('PEXPIRE', KEYS[1], ttl)
return {streak, 0, now, blocked, 0}
`)

// Scores use Redis time so all nodes agree on expiry. The index expires
// with its longest lease even when there are no further scheduler probes.
var activeProxyQuarantinesKey = openAITurnKey("proxy-quarantine", "active")

const proxyQuarantineClock = `
local clock = redis.call('TIME')
local redisNow = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
`

var openAIProxyStreamScript = redis.NewScript(`
local v = redis.call('HMGET', KEYS[1], 'count', 'window', 'last_failure', 'block_until')
local n, started = tonumber(v[1]) or 0, tonumber(v[2]) or 0
local last, blocked = tonumber(v[3]) or 0, tonumber(v[4]) or 0
if #ARGV == 0 then return {n, started, last, blocked, 0} end
local now, threshold = math.max(tonumber(ARGV[1]), last), tonumber(ARGV[2])
local window, collapse, quarantine = tonumber(ARGV[3]), tonumber(ARGV[4]), tonumber(ARGV[5])
if now < blocked then return {n, started, last, blocked, 0} end
if blocked > 0 or now - started > window or n == 0 then
  n, started, blocked = 0, now, 0
end
if last > 0 and now - last < collapse then return {n, started, last, blocked, 0} end
n = n + 1
local tripped, ttl = 0, math.max(window - (now - started) + 1, collapse)
if n >= threshold then
  tripped, blocked, ttl = 1, now + quarantine, quarantine
  ` + proxyQuarantineClock + `
  redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', redisNow)
  redis.call('ZADD', KEYS[2], redisNow + ttl, KEYS[1])
  if redis.call('PTTL', KEYS[2]) < ttl then redis.call('PEXPIRE', KEYS[2], ttl) end
end
redis.call('HSET', KEYS[1], 'count', n, 'window', started, 'last_failure', now, 'block_until', blocked)
redis.call('PEXPIRE', KEYS[1], ttl)
return {n, started, now, blocked, tripped}
`)

func (c *gatewayCache) openAICircuit(ctx context.Context, script *redis.Script, keys []string, args ...any) (service.OpenAICircuitState, error) {
	client, err := c.openAITurnClient(ctx)
	if err != nil {
		return service.OpenAICircuitState{}, err
	}
	v, err := script.Run(ctx, client, keys, args...).Int64Slice()
	if err != nil {
		return service.OpenAICircuitState{}, err
	}
	fromMillis := func(ms int64) time.Time {
		if ms == 0 {
			return time.Time{}
		}
		return time.UnixMilli(ms)
	}
	return service.OpenAICircuitState{Failures: int(v[0]), WindowStart: fromMillis(v[1]), LastFailure: fromMillis(v[2]), BlockUntil: fromMillis(v[3]), Tripped: v[4] == 1}, nil
}

func openAIModelTransientKey(accountID int64, model string) string {
	return openAITurnKey("model-transient", strconv.FormatInt(accountID, 10)+"\x00"+model)
}

func (c *gatewayCache) OpenAIModelTransient(ctx context.Context, accountID int64, model string, failure *service.OpenAIModelFailure) (service.OpenAICircuitState, error) {
	var args []any
	if failure != nil {
		args = []any{failure.At.UnixMilli(), failure.StreakTTL.Milliseconds(), failure.ShortCooldown.Milliseconds(), failure.LongCooldown.Milliseconds()}
	}
	return c.openAICircuit(ctx, openAIModelTransientScript, []string{openAIModelTransientKey(accountID, model)}, args...)
}

func (c *gatewayCache) DeleteOpenAIModelTransient(ctx context.Context, accountID int64, model string) error {
	return c.deleteOpenAIRuntime(ctx, openAIModelTransientKey(accountID, model))
}

func openAIProxyCircuitKey(accountID, proxyID int64) string {
	return openAITurnKey("proxy-stream", fmt.Sprintf("%d:%d", accountID, proxyID))
}

func (c *gatewayCache) OpenAIProxyStream(ctx context.Context, accountID, proxyID int64, failure *service.OpenAIProxyFailure) (service.OpenAICircuitState, error) {
	var args []any
	if failure != nil {
		args = []any{failure.At.UnixMilli(), failure.Threshold, failure.Window.Milliseconds(), failure.Collapse.Milliseconds(), failure.Quarantine.Milliseconds()}
	}
	return c.openAICircuit(ctx, openAIProxyStreamScript, []string{openAIProxyCircuitKey(accountID, proxyID), activeProxyQuarantinesKey}, args...)
}

func (c *gatewayCache) DeleteOpenAIProxyStream(ctx context.Context, accountID, proxyID int64) error {
	client, err := c.openAITurnClient(ctx)
	if err != nil {
		return err
	}
	key := openAIProxyCircuitKey(accountID, proxyID)
	pipe := client.TxPipeline()
	pipe.Del(ctx, key)
	pipe.ZRem(ctx, activeProxyQuarantinesKey, key)
	_, err = pipe.Exec(ctx)
	return err
}

var activeProxyQuarantinesScript = redis.NewScript(proxyQuarantineClock + `
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', redisNow)
return redis.call('ZCARD', KEYS[1])
`)

func (c *gatewayCache) ActiveOpenAIProxyQuarantines(ctx context.Context) (int, error) {
	client, err := c.openAITurnClient(ctx)
	if err != nil {
		return 0, err
	}
	return activeProxyQuarantinesScript.Run(ctx, client, []string{activeProxyQuarantinesKey}).Int()
}

const (
	grokVideoPendingBillingPrefix = "grok_video_pending:"
	grokVideoBilledPrefix         = "grok_video_billed:"
)

func (c *gatewayCache) SetGrokVideoPendingBilling(ctx context.Context, key string, payload []byte, ttl time.Duration) error {
	if c == nil || c.rdb == nil {
		return errors.New("gateway cache unavailable")
	}
	key = strings.TrimSpace(key)
	if key == "" || len(payload) == 0 {
		return errors.New("invalid grok video pending billing payload")
	}
	if ttl <= 0 {
		ttl = 24 * time.Hour
	}
	return c.rdb.Set(ctx, grokVideoPendingBillingPrefix+key, payload, ttl).Err()
}

func (c *gatewayCache) GetGrokVideoPendingBilling(ctx context.Context, key string) ([]byte, error) {
	if c == nil || c.rdb == nil {
		return nil, errors.New("gateway cache unavailable")
	}
	key = strings.TrimSpace(key)
	if key == "" {
		return nil, errors.New("invalid grok video pending billing key")
	}
	val, err := c.rdb.Get(ctx, grokVideoPendingBillingPrefix+key).Bytes()
	if err != nil {
		if errors.Is(err, redis.Nil) {
			return nil, nil
		}
		return nil, err
	}
	return val, nil
}

func (c *gatewayCache) ClaimGrokVideoBilled(ctx context.Context, key string, ttl time.Duration) (bool, error) {
	if c == nil || c.rdb == nil {
		return false, errors.New("gateway cache unavailable")
	}
	key = strings.TrimSpace(key)
	if key == "" {
		return false, errors.New("invalid grok video billed key")
	}
	if ttl <= 0 {
		ttl = 48 * time.Hour
	}
	return c.rdb.SetNX(ctx, grokVideoBilledPrefix+key, "1", ttl).Result()
}

func (c *gatewayCache) ReleaseGrokVideoBilled(ctx context.Context, key string) error {
	if c == nil || c.rdb == nil {
		return errors.New("gateway cache unavailable")
	}
	key = strings.TrimSpace(key)
	if key == "" {
		return errors.New("invalid grok video billed key")
	}
	return c.rdb.Del(ctx, grokVideoBilledPrefix+key).Err()
}

// Compile-time assertion: gatewayCache must implement CyberSessionBlockStore.
var _ service.CyberSessionBlockStore = (*gatewayCache)(nil)
var _ service.LiveCallStore = (*gatewayCache)(nil)
var _ service.GeminiResponsesStateCache = (*gatewayCache)(nil)

const (
	geminiResponsesStatePrefix     = "gemini_responses_state:"
	geminiResponsesStateDefaultTTL = 24 * time.Hour
)

func (c *gatewayCache) SetGeminiResponsesState(ctx context.Context, responseID string, payload []byte, ttl time.Duration) error {
	if c == nil || c.rdb == nil {
		return errors.New("gateway cache unavailable")
	}
	responseID = strings.TrimSpace(responseID)
	if responseID == "" || len(payload) == 0 {
		return nil
	}
	if ttl <= 0 {
		ttl = geminiResponsesStateDefaultTTL
	}
	return c.rdb.Set(ctx, geminiResponsesStatePrefix+responseID, payload, ttl).Err()
}

func (c *gatewayCache) GetGeminiResponsesState(ctx context.Context, responseID string) ([]byte, error) {
	if c == nil || c.rdb == nil {
		return nil, errors.New("gateway cache unavailable")
	}
	responseID = strings.TrimSpace(responseID)
	if responseID == "" {
		return nil, service.ErrGeminiResponsesStateNotFound
	}
	val, err := c.rdb.Get(ctx, geminiResponsesStatePrefix+responseID).Bytes()
	if err != nil {
		if errors.Is(err, redis.Nil) {
			return nil, service.ErrGeminiResponsesStateNotFound
		}
		return nil, err
	}
	return val, nil
}

const reasoningContentPrefix = "reasoning_content:"

// reasoningContentDefaultTTL 是 reasoning 缓存的默认过期时间。Codex 会话可能
// 跨多天恢复，取 7 天；调用方传入非正 TTL 时兜底。
const reasoningContentDefaultTTL = 7 * 24 * time.Hour

// SetReasoningContent 按 reasoning item id 缓存 reasoning 全文。
// itemID 或 content 为空时直接返回 nil（无可缓存内容，属正常情况而非错误）。
func (c *gatewayCache) SetReasoningContent(ctx context.Context, itemID string, content string, ttl time.Duration) error {
	if c == nil || c.rdb == nil {
		return errors.New("gateway cache unavailable")
	}
	itemID = strings.TrimSpace(itemID)
	if itemID == "" || content == "" {
		return nil
	}
	if ttl <= 0 {
		ttl = reasoningContentDefaultTTL
	}
	return c.rdb.Set(ctx, reasoningContentPrefix+itemID, content, ttl).Err()
}

// GetReasoningContent 返回缓存的 reasoning 全文；未命中返回
// service.ErrReasoningContentNotFound。
func (c *gatewayCache) GetReasoningContent(ctx context.Context, itemID string) (string, error) {
	if c == nil || c.rdb == nil {
		return "", errors.New("gateway cache unavailable")
	}
	itemID = strings.TrimSpace(itemID)
	if itemID == "" {
		return "", service.ErrReasoningContentNotFound
	}
	val, err := c.rdb.Get(ctx, reasoningContentPrefix+itemID).Result()
	if err != nil {
		if errors.Is(err, redis.Nil) {
			return "", service.ErrReasoningContentNotFound
		}
		return "", err
	}
	return val, nil
}

const (
	cyberSessionBlockPrefix             = "cyber_session_block:"
	cyberSessionScopePrefix             = "cyber_session_scope:"
	cyberSessionTranscriptLengthsPrefix = "cyber_session_transcript_lengths:"
	cyberSessionRedisCommandMaxKeys     = 128
)

func cyberSessionTranscriptLengthsKey(apiKeyID int64) string {
	return cyberSessionTranscriptLengthsPrefix + strconv.FormatInt(apiKeyID, 10)
}

// SetCyberSessionBlocked writes exact blocks in bounded transactions. The
// transcript length index and the coarse scope are activated only after all
// exact blocks have been stored.
func (c *gatewayCache) SetCyberSessionBlocked(ctx context.Context, block service.CyberSessionBlock, ttl time.Duration) error {
	if len(block.Keys) == 0 {
		return nil
	}
	exactKeys := make([]string, 0, cyberSessionRedisCommandMaxKeys)
	flush := func() error {
		if len(exactKeys) == 0 {
			return nil
		}
		pipe := c.rdb.TxPipeline()
		for _, key := range exactKeys {
			pipe.Set(ctx, cyberSessionBlockPrefix+key, "1", ttl)
		}
		_, err := pipe.Exec(ctx)
		exactKeys = exactKeys[:0]
		return err
	}
	for _, key := range block.Keys {
		if key != "" {
			exactKeys = append(exactKeys, key)
			if len(exactKeys) == cyberSessionRedisCommandMaxKeys {
				if err := flush(); err != nil {
					return err
				}
			}
		}
	}
	if err := flush(); err != nil {
		return err
	}
	if block.ScopeKey == "" {
		return nil
	}
	pipe := c.rdb.TxPipeline()
	if len(block.TranscriptLengths) > 0 {
		lengthsKey := cyberSessionTranscriptLengthsKey(block.APIKeyID)
		members := make([]any, len(block.TranscriptLengths))
		for i, length := range block.TranscriptLengths {
			members[i] = length
		}
		pipe.SAdd(ctx, lengthsKey, members...)
		pipe.Expire(ctx, lengthsKey, ttl)
	}
	pipe.Set(ctx, cyberSessionScopePrefix+block.ScopeKey, "1", ttl)
	_, err := pipe.Exec(ctx)
	return err
}

// cyberSessionTranscriptLengthsScript reads the API key's length index only
// when the source scope is active, keeping inactive sources to one EXISTS.
var cyberSessionTranscriptLengthsScript = redis.NewScript(`
	if redis.call('EXISTS', KEYS[1]) == 0 then
		return {}
	end
	return redis.call('SMEMBERS', KEYS[2])
`)

func (c *gatewayCache) CyberSessionTranscriptLengths(ctx context.Context, apiKeyID int64, scopeKey string) ([]int, error) {
	if scopeKey == "" {
		return nil, nil
	}
	members, err := cyberSessionTranscriptLengthsScript.Run(ctx, c.rdb, []string{
		cyberSessionScopePrefix + scopeKey,
		cyberSessionTranscriptLengthsKey(apiKeyID),
	}).StringSlice()
	if err != nil {
		return nil, err
	}
	lengths := make([]int, 0, len(members))
	for _, member := range members {
		length, err := strconv.Atoi(member)
		if err != nil {
			return nil, fmt.Errorf("invalid cyber transcript length %q: %w", member, err)
		}
		lengths = append(lengths, length)
	}
	return lengths, nil
}

// FindCyberSessionBlocked checks bounded batches in caller order and stops at
// the first blocked key, preserving the original earliest-match behavior.
func (c *gatewayCache) FindCyberSessionBlocked(ctx context.Context, keys []string) (string, error) {
	if len(keys) == 0 {
		return "", nil
	}
	for start := 0; start < len(keys); start += cyberSessionRedisCommandMaxKeys {
		end := start + cyberSessionRedisCommandMaxKeys
		if end > len(keys) {
			end = len(keys)
		}
		redisKeys := make([]string, end-start)
		for i, key := range keys[start:end] {
			redisKeys[i] = cyberSessionBlockPrefix + key
		}
		values, err := c.rdb.MGet(ctx, redisKeys...).Result()
		if err != nil {
			return "", err
		}
		for i, value := range values {
			if value != nil {
				return keys[start+i], nil
			}
		}
	}
	return "", nil
}

var claimLiveControllerScript = redis.NewScript(`
	local key = KEYS[1]
	local target = ARGV[1]
	local owner = ARGV[2]
	local current = redis.call('HGET', key, 'controller')
	if current == false or current == 'closed' then
		return 0
	end
	if target == 'observer' and current ~= 'pending' then
		return 0
	end
	if target == 'proxy' and current ~= 'pending' and current ~= 'observer' and
		(current ~= 'proxy' or redis.call('HGET', key, 'controller_owner') ~= owner) then
		return 0
	end
	redis.call('HSET', key, 'controller', target, 'controller_owner', owner)
	return 1
`)

var markLiveCallClosedScript = redis.NewScript(`
	local key = KEYS[1]
	if redis.call('EXISTS', key) == 0 then
		return 0
	end
	if redis.call('HGET', key, 'controller') == 'closed' then
		return 0
	end
	redis.call('HSET', key, 'controller', 'closed', 'controller_owner', '')
	redis.call('EXPIRE', key, ARGV[1])
	return 1
`)

var releaseLiveControllerScript = redis.NewScript(`
	local key = KEYS[1]
	if redis.call('HGET', key, 'controller') ~= 'proxy' or
		redis.call('HGET', key, 'controller_owner') ~= ARGV[1] then
		return 0
	end
	redis.call('HSET', key, 'controller', 'pending', 'controller_owner', '')
	return 1
`)

func liveCallKey(callHash string) string {
	return liveCallPrefix + callHash
}

func HashLiveCallID(callID string) string {
	sum := sha256.Sum256([]byte(callID))
	return hex.EncodeToString(sum[:])
}

func (c *gatewayCache) SaveLiveCall(ctx context.Context, record *service.LiveCallRecord, ttl time.Duration) error {
	if record == nil || record.CallHash == "" || record.CallID == "" {
		return fmt.Errorf("invalid live call record")
	}
	values := map[string]any{
		"call_id":          record.CallID,
		"account_id":       record.AccountID,
		"api_key_id":       record.APIKeyID,
		"user_id":          record.UserID,
		"group_id":         record.GroupID,
		"subscription_id":  record.SubscriptionID,
		"lease_id":         record.LeaseID,
		"model":            record.Model,
		"created_at":       record.CreatedAt.UnixMilli(),
		"expires_at":       record.ExpiresAt.UnixMilli(),
		"controller":       record.Controller,
		"controller_owner": record.ControllerOwner,
		"user_agent":       record.UserAgent,
		"ip_address":       record.IPAddress,
		"inbound_endpoint": record.InboundEndpoint,
		"attestation":      record.AttestationCiphertext,
	}
	key := liveCallKey(record.CallHash)
	pipe := c.rdb.TxPipeline()
	pipe.HSet(ctx, key, values)
	pipe.Expire(ctx, key, ttl)
	_, err := pipe.Exec(ctx)
	return err
}

func (c *gatewayCache) GetLiveCall(ctx context.Context, callHash string) (*service.LiveCallRecord, error) {
	values, err := c.rdb.HGetAll(ctx, liveCallKey(callHash)).Result()
	if err != nil {
		return nil, err
	}
	if len(values) == 0 {
		return nil, service.ErrLiveCallNotFound
	}
	parseInt := func(field string) int64 {
		value, _ := strconv.ParseInt(values[field], 10, 64)
		return value
	}
	createdAt := time.UnixMilli(parseInt("created_at"))
	expiresAt := time.UnixMilli(parseInt("expires_at"))
	return &service.LiveCallRecord{
		CallID:                values["call_id"],
		CallHash:              callHash,
		AccountID:             parseInt("account_id"),
		APIKeyID:              parseInt("api_key_id"),
		UserID:                parseInt("user_id"),
		GroupID:               parseInt("group_id"),
		SubscriptionID:        parseInt("subscription_id"),
		LeaseID:               values["lease_id"],
		Model:                 values["model"],
		CreatedAt:             createdAt,
		ExpiresAt:             expiresAt,
		Controller:            values["controller"],
		ControllerOwner:       values["controller_owner"],
		UserAgent:             values["user_agent"],
		IPAddress:             values["ip_address"],
		InboundEndpoint:       values["inbound_endpoint"],
		AttestationCiphertext: values["attestation"],
	}, nil
}

func (c *gatewayCache) ClaimLiveController(ctx context.Context, callHash, controller, owner string) (bool, error) {
	result, err := claimLiveControllerScript.Run(ctx, c.rdb, []string{liveCallKey(callHash)}, controller, owner).Int()
	return result == 1, err
}

func (c *gatewayCache) GetLiveController(ctx context.Context, callHash string) (string, error) {
	value, err := c.rdb.HGet(ctx, liveCallKey(callHash), "controller").Result()
	if err == redis.Nil {
		return "", service.ErrLiveCallNotFound
	}
	return value, err
}

func (c *gatewayCache) ReleaseLiveController(ctx context.Context, callHash, owner string) (bool, error) {
	result, err := releaseLiveControllerScript.Run(ctx, c.rdb, []string{liveCallKey(callHash)}, owner).Int()
	return result == 1, err
}

func (c *gatewayCache) MarkLiveCallClosed(ctx context.Context, callHash string, ttl time.Duration) (bool, error) {
	result, err := markLiveCallClosedScript.Run(ctx, c.rdb, []string{liveCallKey(callHash)}, int64(ttl.Seconds())).Int()
	return result == 1, err
}
