package service

import (
	"context"
	"errors"
	"net"
	"sync/atomic"
	"time"
)

// OpenAIRuntimeCache is an optional GatewayCache capability. A successful
// zero-value read is authoritative. Only errors fall back to local state.
type OpenAIRuntimeCache interface {
	ExtendOpenAIAccountBlock(ctx context.Context, accountID int64, until time.Time) (OpenAIAccountBlock, error)
	GetOpenAIAccountBlock(ctx context.Context, accountID int64) (OpenAIAccountBlock, error)
	// Empty version means explicit recovery. Otherwise compare before clearing.
	ClearOpenAIAccountBlock(ctx context.Context, accountID int64, version string) (bool, error)

	// A zero start reads the existing window without claiming one.
	OpenAIOAuth429RetryStart(ctx context.Context, accountID int64, start time.Time, window, grace time.Duration) (time.Time, error)
	DeleteOpenAIOAuth429Retry(ctx context.Context, accountID int64) error
	IncrementOpenAIOAuth429(ctx context.Context, window time.Duration) (count int64, remaining time.Duration, err error)

	GetOpenAIWSFallback(ctx context.Context, accountID int64) (time.Time, error)
	SetOpenAIWSFallback(ctx context.Context, accountID int64, until time.Time, ttl time.Duration) error
	DeleteOpenAIWSFallback(ctx context.Context, accountID int64) error

	// Nil failures are read-only probes. Non-nil failures atomically update
	// the breaker and return the resulting snapshot for the local fallback.
	OpenAIModelTransient(ctx context.Context, accountID int64, model string, failure *OpenAIModelFailure) (OpenAICircuitState, error)
	DeleteOpenAIModelTransient(ctx context.Context, accountID int64, model string) error
	OpenAIProxyStream(ctx context.Context, accountID, proxyID int64, failure *OpenAIProxyFailure) (OpenAICircuitState, error)
	DeleteOpenAIProxyStream(ctx context.Context, accountID, proxyID int64) error
	ActiveOpenAIProxyQuarantines(ctx context.Context) (int, error)
}

type OpenAIAccountBlock struct {
	Until   time.Time
	Version string
}

type OpenAIModelFailure struct {
	At                                     time.Time
	StreakTTL, ShortCooldown, LongCooldown time.Duration
}

type OpenAIProxyFailure struct {
	At                           time.Time
	Threshold                    int
	Window, Collapse, Quarantine time.Duration
}

type OpenAICircuitState struct {
	Failures                             int
	WindowStart, LastFailure, BlockUntil time.Time
	Tripped                              bool // Only the write that entered quarantine reports true.
}

func openAIRuntimeContext() (context.Context, context.CancelFunc) {
	return withOpenAIWSStateStoreRedisTimeout(context.Background(), openAITurnStateRedisTimeout)
}

type openAIRedisReadBackoff struct {
	retryAt atomic.Int64
}

func (b *openAIRedisReadBackoff) paused() bool {
	return time.Now().UnixNano() < b.retryAt.Load()
}

func (b *openAIRedisReadBackoff) observe(ctx context.Context, err error) {
	var timeout net.Error
	if err != nil && (ctx.Err() != nil || (errors.As(err, &timeout) && timeout.Timeout())) {
		b.retryAt.Store(time.Now().Add(openAITurnStateRedisTimeout).UnixNano())
	}
}

// A scheduler pass can probe hundreds of accounts. After a Redis timeout,
// avoid paying the entire socket timeout again for every candidate. Writes
// and explicit recovery always attempt Redis, even during this short pause.
func readOpenAIRuntime[T any](s *OpenAIGatewayService, read func(context.Context, OpenAIRuntimeCache) (T, error)) (T, bool) {
	var zero T
	cache, ok := s.cache.(OpenAIRuntimeCache)
	if !ok || s.openaiRuntimeReadBackoff.paused() {
		return zero, false
	}
	ctx, cancel := openAIRuntimeContext()
	defer cancel()
	value, err := read(ctx, cache)
	if err != nil {
		s.openaiRuntimeReadBackoff.observe(ctx, err)
		return zero, false
	}
	return value, true
}
