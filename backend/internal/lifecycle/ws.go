package lifecycle

import (
	"context"
	"sync"
	"time"

	coderws "github.com/coder/websocket"
	"github.com/gorilla/websocket"
)

const shutdownReason = "server shutting down"

// WebSockets tracks the *handler* lifetime. net/http stops accounting for a
// connection at hijack, before its lease releases and billing submissions.
type WebSockets struct {
	mu       sync.Mutex
	active   map[*WebSocket]struct{}
	draining bool
	drained  chan struct{}
}

func NewWebSockets() *WebSockets {
	return &WebSockets{active: make(map[*WebSocket]struct{}), drained: make(chan struct{})}
}

type WebSocket struct {
	registry  *WebSockets
	ctx       context.Context
	cancel    context.CancelFunc
	closeConn func()
}

// BeginWebSocket reserves a place before upgrade, closing the race between
// Hijack and attaching the connection. A nil return rejects a late upgrade.
// Defer End before acquiring leases, so they are released before Drain returns.
func BeginWebSocket(ctx context.Context) *WebSocket {
	state := FromContext(ctx)
	if state == nil || state.WebSockets == nil {
		return &WebSocket{ctx: ctx}
	}
	registry := state.WebSockets
	registry.mu.Lock()
	defer registry.mu.Unlock()
	if registry.draining || !state.Accepting() {
		return nil
	}
	ctx, cancel := context.WithCancel(ctx)
	s := &WebSocket{registry: registry, ctx: ctx, cancel: cancel}
	registry.active[s] = struct{}{}
	return s
}

func (s *WebSocket) Context() context.Context { return s.ctx }

func (s *WebSocket) End() {
	r := s.registry
	if r == nil {
		return
	}
	s.cancel()
	r.mu.Lock()
	defer r.mu.Unlock()
	if _, ok := r.active[s]; !ok {
		return
	}
	delete(r.active, s)
	if r.draining && len(r.active) == 0 {
		close(r.drained)
	}
}

func (s *WebSocket) Attach(conn *coderws.Conn) {
	s.attach(func() { _ = conn.Close(coderws.StatusGoingAway, shutdownReason) })
}

func (s *WebSocket) AttachAdmin(conn *websocket.Conn) {
	s.attach(func() {
		// WriteControl is safe alongside the admin push loop's data writer.
		_ = conn.WriteControl(websocket.CloseMessage,
			websocket.FormatCloseMessage(websocket.CloseGoingAway, shutdownReason),
			time.Now().Add(time.Second))
		_ = conn.Close()
	})
}

func (s *WebSocket) attach(closeConn func()) {
	r := s.registry
	if r == nil {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if _, active := r.active[s]; !active || s.closeConn != nil {
		return
	}
	s.closeConn = closeConn
	if r.draining {
		go s.shutdown()
	}
}

// Give the close frame a chance to reach the peer before canceling any reads.
// A silent peer must not keep upstream work running until the process deadline.
func (s *WebSocket) shutdown() {
	interrupt := time.AfterFunc(2*time.Second, s.cancel)
	defer interrupt.Stop()
	defer s.cancel()
	s.closeConn()
}

// Drain closes all attached sockets in parallel, including registrations that
// finish upgrading during drain. It shares the HTTP server's overall deadline.
func (r *WebSockets) Drain(ctx context.Context) error {
	if r == nil {
		return nil
	}
	r.mu.Lock()
	if !r.draining {
		r.draining = true
		if len(r.active) == 0 {
			close(r.drained)
		}
		for s := range r.active {
			if s.closeConn != nil {
				go s.shutdown()
			}
		}
	}
	r.mu.Unlock()
	select {
	case <-r.drained:
		return nil
	case <-ctx.Done():
		r.mu.Lock()
		for s := range r.active {
			s.cancel()
		}
		r.mu.Unlock()
		return ctx.Err()
	}
}
