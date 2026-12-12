package repository

import (
	"context"
	"fmt"
	"strconv"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/redis/go-redis/v9"
)

// 并发控制缓存常量定义
//
// 性能优化说明：
// 原实现使用 SCAN 命令遍历独立的槽位键（concurrency:account:{id}:{requestID}），
// 在高并发场景下 SCAN 需要多次往返，且遍历大量键时性能下降明显。
//
// 新实现改用 Redis 有序集合（Sorted Set）：
// 1. 每个账号/用户只有一个键，成员为 requestID，分数为时间戳
// 2. 使用 ZCARD 原子获取并发数，时间复杂度 O(1)
// 3. 使用 ZREMRANGEBYSCORE 清理过期槽位，避免手动管理 TTL
// 4. 单次 Redis 调用完成计数，减少网络往返
const (
	// 并发槽位键前缀（有序集合）
	// 格式: concurrency:account:{accountID}
	accountSlotKeyPrefix = "concurrency:account:"
	// 格式: concurrency:user:{userID}
	userSlotKeyPrefix = "concurrency:user:"
	// 格式: concurrency:api_key:{apiKeyID}
	apiKeySlotKeyPrefix      = "concurrency:api_key:"
	liveAccountSlotKeyPrefix = "concurrency:live:account:"
	liveUserSlotKeyPrefix    = "concurrency:live:user:"
	liveAPIKeySlotKeyPrefix  = "concurrency:live:api_key:"
	// API-key-scoped client WebSocket ingress leases use a shorter TTL than
	// ordinary request slots, because idle ingress sessions do not hold a turn slot.
	openAIWSIngressLeaseKeyPrefix  = "concurrency:openai_ws_ingress:api_key:"
	openAIWSIngressLeaseTTLSeconds = 60
	liveLeaseTTLSeconds            = int(service.LiveLeaseTTL / time.Second)
	// 等待队列计数器格式: concurrency:wait:{userID}
	waitQueueKeyPrefix = "concurrency:wait:"
	// 账号级等待队列计数器格式: wait:account:{accountID}
	accountWaitKeyPrefix = "wait:account:"

	// 默认槽位过期时间（分钟），可通过配置覆盖
	defaultSlotTTLMinutes = 15

	// 活跃索引用来替代后台任务全量 SCAN 槽位键。
	// member 为账号/用户 ID，score 为最早需要复核的过期时间（Redis Unix 秒）。
	accountActiveIndexKey = "concurrency:account:active_index" // ZSET member=accountID, score=expireAtUnixSeconds
	userActiveIndexKey    = "concurrency:user:active_index"    // ZSET member=userID, score=expireAtUnixSeconds

	// 后台清理只按批处理索引候选，避免单次任务占用 Redis 太久。
	activeIndexCleanupBatchSize  = 1000
	activeIndexPipelineChunkSize = 500

	// 与旧的整数等待计数分开。新请求不会续期、删除或递减其他进程的旧计数。
	waitLeasePrefix = "concurrency:wait_lease:"
)

// Use fractional Redis seconds for the full lease duration even near a second
// boundary. Existing integer scores remain valid.
const leaseClockLua = `
	redis.replicate_commands()
	local clock = redis.call('TIME')
	local now = tonumber(clock[1]) + tonumber(clock[2]) / 1000000
`

var (
	// A slot, a waiter and the active index share one atomic update. In
	// particular, a delayed cleanup can never ZREM an index entry after a
	// competing acquisition has installed a new owner. As with Live leases,
	// this requires all keys on the same Redis server.
	leaseScript = redis.NewScript(leaseClockLua + `
		local slots, live, legacy, waits, idx = unpack(KEYS)
		local id, op, token = ARGV[1], ARGV[2], ARGV[3]
		local limit, slotTTL, waitTTL, liveTTL = tonumber(ARGV[4]), tonumber(ARGV[5]), tonumber(ARGV[6]), tonumber(ARGV[7])
		redis.call('ZREMRANGEBYSCORE', slots, '-inf', now - slotTTL)
		redis.call('ZREMRANGEBYSCORE', live, '-inf', now - liveTTL)
		redis.call('ZREMRANGEBYSCORE', waits, '-inf', now - waitTTL)
		local oldCount = math.max(0, tonumber(redis.call('GET', legacy) or '0'))
		local waiting = oldCount + redis.call('ZCARD', waits)
		local used = redis.call('ZCARD', slots) + redis.call('ZCARD', live)
		if op == 'load' then return {used, waiting} end
		if op == 'slots' then return used end
		if op == 'waits' then return waiting end

		local function renew(key, ttl, admit)
			if not admit and not redis.call('ZSCORE', key, token) then return 0 end
			redis.call('ZADD', key, now, token)
			redis.call('EXPIRE', key, ttl)
			return 1
		end

		local result = 0
		if op == 'acquire' or op == 'refresh' then
			result = renew(slots, slotTTL, op == 'acquire' and used < limit)
		elseif op == 'enqueue' or op == 'heartbeat' then
			result = renew(waits, waitTTL, op == 'enqueue' and waiting < limit)
		elseif op == 'release' then
			redis.call('ZREM', slots, token)
		elseif op == 'dequeue' then
			redis.call('ZREM', waits, token)
		elseif op == 'increment' and waiting < limit then
			oldCount = redis.call('INCR', legacy)
			redis.call('EXPIRE', legacy, waitTTL)
			result = 1
		elseif op == 'decrement' and oldCount > 0 then
			oldCount = redis.call('DECR', legacy)
		end

		-- Schedule the oldest remaining member, never the last writer.
		-- Repeated refreshes therefore cannot hide a crashed peer.
		local deadline = math.huge
		local function schedule(key, ttl)
			local item = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
			if item[2] then deadline = math.min(deadline, tonumber(item[2]) + ttl) end
		end
		schedule(slots, slotTTL)
		schedule(waits, waitTTL)
		if oldCount > 0 then
			local remaining = redis.call('PTTL', legacy)
			if remaining == -1 then
				-- A pre-migration counter missing its TTL gets one grace period.
				redis.call('EXPIRE', legacy, waitTTL)
				remaining = waitTTL * 1000
			end
			deadline = math.min(deadline, now + remaining / 1000)
		end
		if deadline == math.huge then
			redis.call('ZREM', idx, id)
		else
			redis.call('ZADD', idx, deadline, id)
		end
		return result
	`)

	acquireLiveLeaseScript = redis.NewScript(leaseClockLua + `
		local accountRegular = KEYS[1]
		local accountLive = KEYS[2]
		local userRegular = KEYS[3]
		local userLive = KEYS[4]
		local apiLive = KEYS[5]
		local accountMax = tonumber(ARGV[1])
		local userMax = tonumber(ARGV[2])
		local ttl = tonumber(ARGV[3])
		local leaseID = ARGV[4]
		local replacing = tonumber(ARGV[5])
		local regularTTL = tonumber(ARGV[6])
		redis.call('ZREMRANGEBYSCORE', accountRegular, '-inf', now - regularTTL)
		redis.call('ZREMRANGEBYSCORE', userRegular, '-inf', now - regularTTL)
		local liveExpireBefore = now - ttl
		redis.call('ZREMRANGEBYSCORE', accountLive, '-inf', liveExpireBefore)
		redis.call('ZREMRANGEBYSCORE', userLive, '-inf', liveExpireBefore)
		redis.call('ZREMRANGEBYSCORE', apiLive, '-inf', liveExpireBefore)
		local existing = 0
		for _, key in ipairs({accountLive, userLive, apiLive}) do
			if redis.call('ZSCORE', key, leaseID) then existing = existing + 1 end
		end
		if existing > 0 and existing < 3 then return 0 end
		-- Only a still-owned ordinary reservation may temporarily overlap a
		-- Live reservation. Its release runs after the upstream call is created.
		-- A stale conversion must fail even when there is now spare capacity.
		local function admissible(maximum, regular, live, owner)
			if maximum <= 0 then return true end
			local used = redis.call('ZCARD', regular) + redis.call('ZCARD', live)
			if replacing == 1 then
				if owner == '' or not redis.call('ZSCORE', regular, owner) then return false end
				used = used - 1
			end
			return existing == 3 or used < maximum
		end
		if not admissible(accountMax, accountRegular, accountLive, ARGV[7]) or
		   not admissible(userMax, userRegular, userLive, ARGV[8]) then return 0 end
		redis.call('ZADD', accountLive, now, leaseID)
		redis.call('ZADD', userLive, now, leaseID)
		redis.call('ZADD', apiLive, now, leaseID)
		redis.call('EXPIRE', accountLive, ttl)
		redis.call('EXPIRE', userLive, ttl)
		redis.call('EXPIRE', apiLive, ttl)
		return 1
	`)

	refreshLiveLeaseScript = redis.NewScript(leaseClockLua + `
		local ttl = tonumber(ARGV[1])
		local leaseID = ARGV[2]
		local expireBefore = now - ttl
		for _, key in ipairs(KEYS) do
			redis.call('ZREMRANGEBYSCORE', key, '-inf', expireBefore)
			if redis.call('ZSCORE', key, leaseID) == false then return 0 end
		end
		for _, key in ipairs(KEYS) do
			redis.call('ZADD', key, now, leaseID)
			redis.call('EXPIRE', key, ttl)
		end
		return 1
	`)

	// trackSlotScript 记录 stats-only 槽位，不做并发上限判断。
	// KEYS[1] = 有序集合键
	// ARGV[1] = TTL（秒）
	// ARGV[2] = requestID
	trackSlotScript = redis.NewScript(leaseClockLua + `
		local key, ttl, token = KEYS[1], tonumber(ARGV[1]), ARGV[2]
		redis.call('ZREMRANGEBYSCORE', key, '-inf', now - ttl)
		if ARGV[3] == 'refresh' and not redis.call('ZSCORE', key, token) then return 0 end
		redis.call('ZADD', key, now, token)
		redis.call('EXPIRE', key, ttl)
		return 1
	`)

	// acquireOpenAIWSIngressLeaseScript atomically reaps crashed members and
	// acquires or refreshes one API-key-scoped ingress lease using Redis TIME.
	acquireOpenAIWSIngressLeaseScript = redis.NewScript(leaseClockLua + `
		local key = KEYS[1]
		local maxConnections = tonumber(ARGV[1])
		local ttl = tonumber(ARGV[2])
		local leaseID = ARGV[3]
		local expireBefore = now - ttl
		redis.call('ZREMRANGEBYSCORE', key, '-inf', expireBefore)
		if redis.call('ZSCORE', key, leaseID) ~= false then
			redis.call('ZADD', key, now, leaseID)
			redis.call('EXPIRE', key, ttl)
			return 1
		end
		if redis.call('ZCARD', key) < maxConnections then
			redis.call('ZADD', key, now, leaseID)
			redis.call('EXPIRE', key, ttl)
			return 1
		end
		return 0
	`)

	// refreshOpenAIWSIngressLeaseScript does not recreate a missing member: a
	// process that lost its lease must terminate its local WebSocket instead of
	// silently continuing beyond the distributed cap.
	refreshOpenAIWSIngressLeaseScript = redis.NewScript(leaseClockLua + `
		local key = KEYS[1]
		local ttl = tonumber(ARGV[1])
		local leaseID = ARGV[2]
		local expireBefore = now - ttl
		redis.call('ZREMRANGEBYSCORE', key, '-inf', expireBefore)
		if redis.call('ZSCORE', key, leaseID) == false then
			return 0
		end
		redis.call('ZADD', key, now, leaseID)
		redis.call('EXPIRE', key, ttl)
		return 1
	`)
)

type concurrencyCache struct {
	rdb                 *redis.Client
	slotTTLSeconds      int // 槽位过期时间（秒）
	waitQueueTTLSeconds int // 等待队列过期时间（秒）
}

// NewConcurrencyCache 创建并发控制缓存
// slotTTLMinutes: 槽位过期时间（分钟），0 或负数使用默认值 15 分钟
// waitQueueTTLSeconds: 等待队列过期时间（秒），最大为 slot TTL，0 或负数使用 slot TTL
func NewConcurrencyCache(rdb *redis.Client, slotTTLMinutes int, waitQueueTTLSeconds int) service.ConcurrencyCache {
	if slotTTLMinutes <= 0 {
		slotTTLMinutes = defaultSlotTTLMinutes
	}
	if waitQueueTTLSeconds <= 0 || waitQueueTTLSeconds > slotTTLMinutes*60 {
		waitQueueTTLSeconds = slotTTLMinutes * 60
	}
	return &concurrencyCache{
		rdb:                 rdb,
		slotTTLSeconds:      slotTTLMinutes * 60,
		waitQueueTTLSeconds: waitQueueTTLSeconds,
	}
}

// Helper functions for key generation
func accountSlotKey(accountID int64) string {
	return fmt.Sprintf("%s%d", accountSlotKeyPrefix, accountID)
}

func userSlotKey(userID int64) string {
	return fmt.Sprintf("%s%d", userSlotKeyPrefix, userID)
}

func apiKeySlotKey(apiKeyID int64) string {
	return fmt.Sprintf("%s%d", apiKeySlotKeyPrefix, apiKeyID)
}

func liveAccountSlotKey(accountID int64) string {
	return fmt.Sprintf("%s%d", liveAccountSlotKeyPrefix, accountID)
}

func liveUserSlotKey(userID int64) string {
	return fmt.Sprintf("%s%d", liveUserSlotKeyPrefix, userID)
}

func liveAPIKeySlotKey(apiKeyID int64) string {
	return fmt.Sprintf("%s%d", liveAPIKeySlotKeyPrefix, apiKeyID)
}

func openAIWSIngressLeaseKey(apiKeyID int64) string {
	return fmt.Sprintf("%s%d", openAIWSIngressLeaseKeyPrefix, apiKeyID)
}

func waitQueueKey(userID int64) string {
	return fmt.Sprintf("%s%d", waitQueueKeyPrefix, userID)
}

func accountWaitKey(accountID int64) string {
	return fmt.Sprintf("%s%d", accountWaitKeyPrefix, accountID)
}

// redisUnixSeconds 统一使用 Redis 服务器时间，避免多实例本地时钟漂移导致索引提前/延后过期。
func (c *concurrencyCache) redisUnixSeconds(ctx context.Context) (int64, error) {
	now, err := c.rdb.Time(ctx).Result()
	if err != nil {
		return 0, fmt.Errorf("redis TIME: %w", err)
	}
	return now.Unix(), nil
}

var _ service.ConcurrencyLeaseCache = (*concurrencyCache)(nil)

type slotIndexSpec struct {
	kind, indexKey            string
	slotKey, liveKey, waitKey func(int64) string
}

var (
	accountSlotIndex = slotIndexSpec{"account", accountActiveIndexKey, accountSlotKey, liveAccountSlotKey, accountWaitKey}
	userSlotIndex    = slotIndexSpec{"user", userActiveIndexKey, userSlotKey, liveUserSlotKey, waitQueueKey}
)

func (s slotIndexSpec) waitLeaseKey(id int64) string {
	return waitLeasePrefix + s.kind + ":" + strconv.FormatInt(id, 10)
}

func (s slotIndexSpec) keys(id int64) []string {
	return []string{s.slotKey(id), s.liveKey(id), s.waitKey(id), s.waitLeaseKey(id), s.indexKey}
}

func (c *concurrencyCache) LeaseDurations() (time.Duration, time.Duration) {
	return time.Duration(c.slotTTLSeconds) * time.Second, time.Duration(c.waitQueueTTLSeconds) * time.Second
}

func (c *concurrencyCache) operation(ctx context.Context, spec slotIndexSpec, id int64, op, token string, limit int) *redis.Cmd {
	return leaseScript.Run(ctx, c.rdb, spec.keys(id), id, op, token, limit, c.slotTTLSeconds, c.waitQueueTTLSeconds, liveLeaseTTLSeconds)
}

func (c *concurrencyCache) lease(ctx context.Context, kind string, id int64, op, token string, limit int) (bool, error) {
	if token == "" || id <= 0 {
		return false, fmt.Errorf("invalid lease identity")
	}
	var spec slotIndexSpec
	switch kind {
	case "user":
		spec = userSlotIndex
	case "account":
		spec = accountSlotIndex
	default:
		return false, fmt.Errorf("unsupported lease kind")
	}
	result, err := c.operation(ctx, spec, id, op, token, limit).Int()
	return result == 1, err
}

func (c *concurrencyCache) RefreshSlot(ctx context.Context, kind string, id int64, token string) (bool, error) {
	if kind == "api_key" && token != "" && id > 0 {
		result, err := trackSlotScript.Run(ctx, c.rdb, []string{apiKeySlotKey(id)}, c.slotTTLSeconds, token, "refresh").Int()
		return result == 1, err
	}
	return c.lease(ctx, kind, id, "refresh", token, 0)
}

func (c *concurrencyCache) AcquireWait(ctx context.Context, kind string, id int64, max int, token string) (bool, error) {
	return c.lease(ctx, kind, id, "enqueue", token, max)
}

func (c *concurrencyCache) RefreshWait(ctx context.Context, kind string, id int64, token string) (bool, error) {
	return c.lease(ctx, kind, id, "heartbeat", token, 0)
}

func (c *concurrencyCache) ReleaseWait(ctx context.Context, kind string, id int64, token string) error {
	_, err := c.lease(ctx, kind, id, "dequeue", token, 0)
	return err
}

func (c *concurrencyCache) AcquireAccountSlot(ctx context.Context, id int64, max int, token string) (bool, error) {
	return c.lease(ctx, "account", id, "acquire", token, max)
}

func (c *concurrencyCache) ReleaseAccountSlot(ctx context.Context, id int64, token string) error {
	_, err := c.lease(ctx, "account", id, "release", token, 0)
	return err
}

func (c *concurrencyCache) GetAccountConcurrency(ctx context.Context, id int64) (int, error) {
	return c.operation(ctx, accountSlotIndex, id, "slots", "", 0).Int()
}

func (c *concurrencyCache) AcquireUserSlot(ctx context.Context, id int64, max int, token string) (bool, error) {
	return c.lease(ctx, "user", id, "acquire", token, max)
}

func (c *concurrencyCache) ReleaseUserSlot(ctx context.Context, id int64, token string) error {
	_, err := c.lease(ctx, "user", id, "release", token, 0)
	return err
}

func (c *concurrencyCache) GetUserConcurrency(ctx context.Context, id int64) (int, error) {
	return c.operation(ctx, userSlotIndex, id, "slots", "", 0).Int()
}

func (c *concurrencyCache) TrackAPIKeySlot(ctx context.Context, apiKeyID int64, requestID string) error {
	key := apiKeySlotKey(apiKeyID)
	_, err := trackSlotScript.Run(ctx, c.rdb, []string{key}, c.slotTTLSeconds, requestID).Result()
	return err
}

func (c *concurrencyCache) ReleaseAPIKeySlot(ctx context.Context, apiKeyID int64, requestID string) error {
	key := apiKeySlotKey(apiKeyID)
	return c.rdb.ZRem(ctx, key, requestID).Err()
}

func (c *concurrencyCache) AcquireOpenAIWSIngressLease(ctx context.Context, apiKeyID int64, maxConnections int, leaseID string) (bool, error) {
	if c == nil || c.rdb == nil || apiKeyID <= 0 || maxConnections <= 0 || leaseID == "" {
		return false, nil
	}
	result, err := acquireOpenAIWSIngressLeaseScript.Run(
		ctx,
		c.rdb,
		[]string{openAIWSIngressLeaseKey(apiKeyID)},
		maxConnections,
		openAIWSIngressLeaseTTLSeconds,
		leaseID,
	).Int()
	if err != nil {
		return false, err
	}
	return result == 1, nil
}

func (c *concurrencyCache) RefreshOpenAIWSIngressLease(ctx context.Context, apiKeyID int64, leaseID string) (bool, error) {
	if c == nil || c.rdb == nil || apiKeyID <= 0 || leaseID == "" {
		return false, nil
	}
	result, err := refreshOpenAIWSIngressLeaseScript.Run(
		ctx,
		c.rdb,
		[]string{openAIWSIngressLeaseKey(apiKeyID)},
		openAIWSIngressLeaseTTLSeconds,
		leaseID,
	).Int()
	if err != nil {
		return false, err
	}
	return result == 1, nil
}

func (c *concurrencyCache) ReleaseOpenAIWSIngressLease(ctx context.Context, apiKeyID int64, leaseID string) error {
	if c == nil || c.rdb == nil || apiKeyID <= 0 || leaseID == "" {
		return nil
	}
	return c.rdb.ZRem(ctx, openAIWSIngressLeaseKey(apiKeyID), leaseID).Err()
}

func (c *concurrencyCache) AcquireLiveLease(
	ctx context.Context,
	accountID int64,
	accountMax int,
	userID int64,
	userMax int,
	apiKeyID int64,
	leaseID string,
	replacingRegularSlots bool,
) (bool, error) {
	if c == nil || c.rdb == nil || accountID <= 0 || userID <= 0 || apiKeyID <= 0 || leaseID == "" {
		return false, nil
	}
	replacing := 0
	var accountToken, userToken string
	if replacingRegularSlots {
		replacing = 1
		accountToken = service.RegularSlotToken(ctx, "account", accountID)
		userToken = service.RegularSlotToken(ctx, "user", userID)
	}
	result, err := acquireLiveLeaseScript.Run(ctx, c.rdb, []string{
		accountSlotKey(accountID),
		liveAccountSlotKey(accountID),
		userSlotKey(userID),
		liveUserSlotKey(userID),
		liveAPIKeySlotKey(apiKeyID),
	}, accountMax, userMax, liveLeaseTTLSeconds, leaseID, replacing, c.slotTTLSeconds, accountToken, userToken).Int()
	return result == 1, err
}

func (c *concurrencyCache) RefreshLiveLease(ctx context.Context, accountID, userID, apiKeyID int64, leaseID string) (bool, error) {
	if c == nil || c.rdb == nil || leaseID == "" {
		return false, nil
	}
	result, err := refreshLiveLeaseScript.Run(ctx, c.rdb, []string{
		liveAccountSlotKey(accountID),
		liveUserSlotKey(userID),
		liveAPIKeySlotKey(apiKeyID),
	}, liveLeaseTTLSeconds, leaseID).Int()
	return result == 1, err
}

func (c *concurrencyCache) ReleaseLiveLease(ctx context.Context, accountID, userID, apiKeyID int64, leaseID string) error {
	if c == nil || c.rdb == nil || leaseID == "" {
		return nil
	}
	pipe := c.rdb.TxPipeline()
	pipe.ZRem(ctx, liveAccountSlotKey(accountID), leaseID)
	pipe.ZRem(ctx, liveUserSlotKey(userID), leaseID)
	pipe.ZRem(ctx, liveAPIKeySlotKey(apiKeyID), leaseID)
	_, err := pipe.Exec(ctx)
	return err
}

func (c *concurrencyCache) GetAPIKeyConcurrencyBatch(ctx context.Context, apiKeyIDs []int64) (map[int64]int, error) {
	if len(apiKeyIDs) == 0 {
		return map[int64]int{}, nil
	}

	now, err := c.rdb.Time(ctx).Result()
	if err != nil {
		return nil, fmt.Errorf("redis TIME: %w", err)
	}
	cutoffTime := leaseCutoff(now, c.slotTTLSeconds)
	liveCutoff := leaseCutoff(now, liveLeaseTTLSeconds)
	pipe := c.rdb.TxPipeline()
	type apiKeyCmd struct {
		apiKeyID int64
		zcardCmd *redis.IntCmd
		liveCmd  *redis.IntCmd
	}
	cmds := make([]apiKeyCmd, 0, len(apiKeyIDs))
	for _, apiKeyID := range apiKeyIDs {
		slotKey := apiKeySlotKeyPrefix + strconv.FormatInt(apiKeyID, 10)
		liveKey := liveAPIKeySlotKeyPrefix + strconv.FormatInt(apiKeyID, 10)
		pipe.ZRemRangeByScore(ctx, slotKey, "-inf", cutoffTime)
		pipe.ZRemRangeByScore(ctx, liveKey, "-inf", liveCutoff)
		cmds = append(cmds, apiKeyCmd{
			apiKeyID: apiKeyID,
			zcardCmd: pipe.ZCard(ctx, slotKey),
			liveCmd:  pipe.ZCard(ctx, liveKey),
		})
	}

	if _, err := pipe.Exec(ctx); err != nil {
		return nil, fmt.Errorf("pipeline exec: %w", err)
	}

	result := make(map[int64]int, len(apiKeyIDs))
	for _, cmd := range cmds {
		result[cmd.apiKeyID] = int(cmd.zcardCmd.Val() + cmd.liveCmd.Val())
	}
	return result, nil
}

// Compatibility for legacy callers. New waiters must use the token API.
func (c *concurrencyCache) IncrementWaitCount(ctx context.Context, id int64, max int) (bool, error) {
	n, err := c.operation(ctx, userSlotIndex, id, "increment", "", max).Int()
	return n == 1, err
}

func (c *concurrencyCache) DecrementWaitCount(ctx context.Context, id int64) error {
	return c.operation(ctx, userSlotIndex, id, "decrement", "", 0).Err()
}

func (c *concurrencyCache) IncrementAccountWaitCount(ctx context.Context, id int64, max int) (bool, error) {
	n, err := c.operation(ctx, accountSlotIndex, id, "increment", "", max).Int()
	return n == 1, err
}

func (c *concurrencyCache) DecrementAccountWaitCount(ctx context.Context, id int64) error {
	return c.operation(ctx, accountSlotIndex, id, "decrement", "", 0).Err()
}

func (c *concurrencyCache) GetAccountWaitingCount(ctx context.Context, id int64) (int, error) {
	return c.operation(ctx, accountSlotIndex, id, "waits", "", 0).Int()
}

type leaseLoad struct{ used, waiting int }

func (l leaseLoad) rate(max int) int {
	if max <= 0 {
		return 0
	}
	return (l.used + l.waiting) * 100 / max
}

// Each ID is observed atomically; EVALSHA avoids copying the script per row.
// Only idempotent reads and expiry reconciliation are allowed in this pipeline.
func (c *concurrencyCache) batch(ctx context.Context, spec slotIndexSpec, ids []int64, sweep bool) (map[int64]leaseLoad, error) {
	loads := make(map[int64]leaseLoad, len(ids))
	op := "load"
	if sweep {
		op = "sweep"
	}
	for start := 0; start < len(ids); start += activeIndexPipelineChunkSize {
		chunk := ids[start:min(start+activeIndexPipelineChunkSize, len(ids))]
		cmds := make([]*redis.Cmd, len(chunk))
		for attempt := 0; ; attempt++ {
			pipe := c.rdb.Pipeline()
			for i, id := range chunk {
				cmds[i] = leaseScript.EvalSha(ctx, pipe, spec.keys(id), id, op, "", 0, c.slotTTLSeconds, c.waitQueueTTLSeconds, liveLeaseTTLSeconds)
			}
			_, err := pipe.Exec(ctx)
			if err == nil {
				break
			}
			if attempt != 0 || !redis.HasErrorPrefix(err, "NOSCRIPT") {
				return nil, err
			}
			if err = leaseScript.Load(ctx, c.rdb).Err(); err != nil {
				return nil, err
			}
		}
		if !sweep {
			for i, cmd := range cmds {
				pair, err := cmd.Int64Slice()
				if err != nil {
					return nil, err
				}
				if len(pair) != 2 {
					return nil, fmt.Errorf("invalid lease load")
				}
				loads[chunk[i]] = leaseLoad{int(pair[0]), int(pair[1])}
			}
		}
	}
	return loads, nil
}

func (c *concurrencyCache) GetAccountConcurrencyBatch(ctx context.Context, ids []int64) (map[int64]int, error) {
	loads, err := c.batch(ctx, accountSlotIndex, ids, false)
	if err != nil {
		return nil, err
	}
	counts := make(map[int64]int, len(ids))
	for id, l := range loads {
		counts[id] = l.used
	}
	return counts, nil
}

func (c *concurrencyCache) GetAccountsLoadBatch(ctx context.Context, accounts []service.AccountWithConcurrency) (map[int64]*service.AccountLoadInfo, error) {
	ids := make([]int64, len(accounts))
	for i, a := range accounts {
		ids[i] = a.ID
	}
	loads, err := c.batch(ctx, accountSlotIndex, ids, false)
	if err != nil {
		return nil, err
	}
	result := make(map[int64]*service.AccountLoadInfo, len(accounts))
	for _, a := range accounts {
		l := loads[a.ID]
		result[a.ID] = &service.AccountLoadInfo{AccountID: a.ID, CurrentConcurrency: l.used, WaitingCount: l.waiting, LoadRate: l.rate(a.MaxConcurrency)}
	}
	return result, nil
}

func (c *concurrencyCache) GetUsersLoadBatch(ctx context.Context, users []service.UserWithConcurrency) (map[int64]*service.UserLoadInfo, error) {
	ids := make([]int64, len(users))
	for i, u := range users {
		ids[i] = u.ID
	}
	loads, err := c.batch(ctx, userSlotIndex, ids, false)
	if err != nil {
		return nil, err
	}
	result := make(map[int64]*service.UserLoadInfo, len(users))
	for _, u := range users {
		l := loads[u.ID]
		result[u.ID] = &service.UserLoadInfo{UserID: u.ID, CurrentConcurrency: l.used, WaitingCount: l.waiting, LoadRate: l.rate(u.MaxConcurrency)}
	}
	return result, nil
}

func (c *concurrencyCache) CleanupExpiredAccountSlots(ctx context.Context, id int64) error {
	return c.operation(ctx, accountSlotIndex, id, "sweep", "", 0).Err()
}

func leaseCutoff(now time.Time, ttlSeconds int) string {
	return strconv.FormatFloat(float64(now.Unix()-int64(ttlSeconds))+float64(now.Nanosecond())/1e9, 'f', 6, 64)
}

func (c *concurrencyCache) CleanupExpiredAccountSlotKeys(ctx context.Context) error {
	now, err := c.rdb.Time(ctx).Result()
	if err != nil {
		return fmt.Errorf("redis TIME: %w", err)
	}
	for _, spec := range []slotIndexSpec{accountSlotIndex, userSlotIndex} {
		members, err := c.rdb.ZRangeArgs(ctx, redis.ZRangeArgs{
			Key: spec.indexKey, Start: "-inf", Stop: leaseCutoff(now, 0), ByScore: true, Count: activeIndexCleanupBatchSize,
		}).Result()
		if err != nil {
			return err
		}
		ids := make([]int64, 0, len(members))
		for _, member := range members {
			id, err := strconv.ParseInt(member, 10, 64)
			if err != nil || id <= 0 || strconv.FormatInt(id, 10) != member {
				if err := c.rdb.ZRem(ctx, spec.indexKey, member).Err(); err != nil {
					return err
				}
				continue
			}
			ids = append(ids, id)
		}
		if _, err := c.batch(ctx, spec, ids, true); err != nil {
			return err
		}
	}
	return nil
}

// A process prefix is never proof of death. Preserve the interface during
// migration; startup and periodic sweeps use the same expiration semantics.
func (c *concurrencyCache) CleanupStaleProcessSlots(ctx context.Context, _ string) error {
	return c.CleanupExpiredAccountSlotKeys(ctx)
}
