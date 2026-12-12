// Package lifecycle coordinates readiness, HTTP admission and WebSocket drain
// for one application instance.
package lifecycle

import (
	"context"
	"sync/atomic"
	"time"
)

const (
	starting uint32 = iota
	serving
	withdrawing
	draining
)

type State struct {
	*WebSockets
	phase   atomic.Uint32
	timeout time.Duration
	checks  [2]func(context.Context) error
	probes  chan struct{}
}

func New(timeout time.Duration, pg, redis func(context.Context) error) *State {
	return &State{
		WebSockets: NewWebSockets(),
		timeout:    timeout,
		checks:     [2]func(context.Context) error{pg, redis},
		// Bound public probe fan-out even when a driver ignores cancellation.
		probes: make(chan struct{}, 16),
	}
}

type stateKey struct{}

func WithState(ctx context.Context, state *State) context.Context {
	return context.WithValue(ctx, stateKey{}, state)
}

func FromContext(ctx context.Context) *State {
	state, _ := ctx.Value(stateKey{}).(*State)
	return state
}

// MarkInitialized cannot restore readiness once termination has started.
func (s *State) MarkInitialized() { s.phase.CompareAndSwap(starting, serving) }

func (s *State) Withdraw() {
	for phase := s.phase.Load(); phase < withdrawing; phase = s.phase.Load() {
		if s.phase.CompareAndSwap(phase, withdrawing) {
			return
		}
	}
}

func (s *State) StopAdmission() { s.phase.Store(draining) }

func (s *State) Accepting() bool {
	p := s.phase.Load()
	return p == serving || p == withdrawing
}

// Ready checks both dependencies concurrently against one absolute deadline.
// Re-check the phase after both pings in case a signal arrived mid-probe.
func (s *State) Ready(parent context.Context) bool {
	if s == nil || s.phase.Load() != serving {
		return false
	}
	ctx, cancel := context.WithTimeout(parent, s.timeout)
	defer cancel()
	results := make(chan bool, len(s.checks))
	for _, check := range s.checks {
		select {
		case s.probes <- struct{}{}:
			go func() {
				defer func() { <-s.probes }()
				results <- check != nil && check(ctx) == nil
			}()
		default:
			return false
		}
	}
	for range s.checks {
		select {
		case ok := <-results:
			if !ok {
				return false
			}
		case <-ctx.Done():
			return false
		}
	}
	return ctx.Err() == nil && s.phase.Load() == serving
}
