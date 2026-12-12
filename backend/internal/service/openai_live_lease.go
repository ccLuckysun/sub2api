package service

import (
	"context"
	"sync"
	"time"
)

type liveSlotScopeKey struct{}
type regularSlotKey struct {
	kind string
	id   int64
}

// WithLiveSlotTracking creates a request-local bridge from the user gate and
// account scheduler to Redis' Live handoff. Never accept a token from the client.
func WithLiveSlotTracking(ctx context.Context) context.Context {
	return context.WithValue(ctx, liveSlotScopeKey{}, new(sync.Map))
}

// WithRegularSlotToken associates an already acquired reservation with a
// specific handoff, without changing the calling context.
func WithRegularSlotToken(ctx context.Context, kind string, id int64, token string) context.Context {
	return context.WithValue(ctx, regularSlotKey{kind, id}, token)
}

func RegularSlotToken(ctx context.Context, kind string, id int64) string {
	if ctx == nil {
		return ""
	}
	key := regularSlotKey{kind, id}
	if value, ok := ctx.Value(key).(string); ok {
		return value
	}
	if scope, ok := ctx.Value(liveSlotScopeKey{}).(*sync.Map); ok {
		value, _ := scope.Load(key)
		token, _ := value.(string)
		return token
	}
	return ""
}

func trackLiveReservation(ctx context.Context, kind string, id int64, token string, release func()) func() {
	if ctx == nil {
		return release
	}
	scope, ok := ctx.Value(liveSlotScopeKey{}).(*sync.Map)
	if !ok {
		return release
	}
	key := regularSlotKey{kind, id}
	scope.Store(key, token)
	return func() {
		scope.CompareAndDelete(key, token)
		release()
	}
}

// LiveLeaseTTL is also used by Redis to trim expired Live reservations.
const LiveLeaseTTL = 60 * time.Second

// Keep the heartbeat independent of any particular sideband connection.
// Never publish an old call or dial its sideband without a fresh confirmation.
func (s *OpenAIGatewayService) keepLiveLease(parent context.Context, record *LiveCallRecord, since time.Time) (context.Context, func(), error) {
	cache, err := s.liveConcurrencyCache()
	if err != nil {
		return nil, nil, err
	}
	refresh := func(ctx context.Context, _ string, _ int64, _ string) (bool, error) {
		return cache.RefreshLiveLease(ctx, record.AccountID, record.UserID, record.APIKeyID, record.LeaseID)
	}
	if since.IsZero() {
		since = time.Now()
		probe, cancel := context.WithTimeout(parent, liveRedisOperationTimeout)
		owned, err := refresh(probe, "live", record.AccountID, record.LeaseID)
		cancel()
		if err != nil {
			return nil, nil, err
		}
		if !owned {
			return nil, nil, ErrLiveUnavailable
		}
	}
	ctx, cancel := context.WithCancelCause(parent)
	stop := renewMember(LiveLeaseTTL, since, "live", record.AccountID, record.LeaseID, refresh,
		func() { cancel(ErrLiveUnavailable) })
	return ctx, func() { stop(); cancel(nil) }, nil
}
