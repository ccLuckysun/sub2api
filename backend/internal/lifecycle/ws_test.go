package lifecycle

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	coderws "github.com/coder/websocket"
	"github.com/gorilla/websocket"
	"github.com/stretchr/testify/require"
)

func TestWebSocketDrainSendsGoingAwayAndWaitsForCleanup(t *testing.T) {
	for _, transport := range []string{"gateway", "admin"} {
		t.Run(transport, func(t *testing.T) {
			state := New(time.Second, nil, nil)
			state.MarkInitialized()
			ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
			defer cancel()
			attached := make(chan struct{})
			cleanup := make(chan struct{})
			released := make(chan struct{})
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				s := BeginWebSocket(WithState(r.Context(), state))
				if s == nil {
					w.WriteHeader(http.StatusServiceUnavailable)
					return
				}
				defer s.End()
				defer func() {
					// Simulate the ingress lease's deferred release.
					select {
					case <-cleanup:
						close(released)
					case <-ctx.Done():
					}
				}()
				if transport == "admin" {
					var upgrader websocket.Upgrader
					conn, err := upgrader.Upgrade(w, r, nil)
					if err != nil {
						return
					}
					defer conn.Close()
					s.AttachAdmin(conn)
					close(attached)
					_, _, _ = conn.ReadMessage()
				} else {
					conn, err := coderws.Accept(w, r, nil)
					if err != nil {
						return
					}
					defer conn.CloseNow()
					s.Attach(conn)
					close(attached)
					_, _, _ = conn.Read(s.Context())
				}
			}))
			defer srv.Close()
			client, _, err := coderws.Dial(ctx, "ws"+strings.TrimPrefix(srv.URL, "http"), &coderws.DialOptions{HTTPClient: srv.Client()})
			require.NoError(t, err)
			defer client.CloseNow()
			select {
			case <-attached:
			case <-ctx.Done():
				t.Fatal("handler did not register its WebSocket")
			}
			result := make(chan error, 1)
			go func() { result <- state.WebSockets.Drain(ctx) }()
			_, _, err = client.Read(ctx)
			var closeErr coderws.CloseError
			require.ErrorAs(t, err, &closeErr)
			require.Equal(t, coderws.StatusGoingAway, closeErr.Code)
			require.Equal(t, "server shutting down", closeErr.Reason)
			require.Nil(t, BeginWebSocket(WithState(ctx, state)))
			select {
			case <-result:
				t.Fatal("drain returned before registry cleanup")
			default:
			}
			close(cleanup)
			require.NoError(t, <-result)
			select {
			case <-released:
			default:
				t.Fatal("drain did not wait for release")
			}
			require.NoError(t, state.WebSockets.Drain(ctx))
		})
	}
}

func TestWebSocketDrainConcurrentUpgrade(t *testing.T) {
	state := New(time.Second, nil, nil)
	state.MarkInitialized()
	ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
	defer cancel()
	request := WithState(ctx, state)
	pending := BeginWebSocket(request)
	attached := BeginWebSocket(request)
	defer pending.End()
	defer attached.End()
	entered := make(chan struct{})
	attached.attach(func() { close(entered) })
	drained := make(chan error, 1)
	go func() { drained <- state.WebSockets.Drain(ctx) }()
	select {
	case <-entered:
	case <-ctx.Done():
		t.Fatal("first connection not closed")
	}
	attached.End()
	require.Nil(t, BeginWebSocket(request))
	// An accepted connection can finish upgrading after drain has started.
	late := make(chan struct{})
	pending.attach(func() { close(late) })
	select {
	case <-late:
	case <-ctx.Done():
		t.Fatal("upgrade fell through the drain race")
	}
	pending.End()
	require.NoError(t, <-drained)
}

func TestWebSocketDrainHonorsDeadline(t *testing.T) {
	state := New(time.Second, nil, nil)
	state.MarkInitialized()
	s := BeginWebSocket(WithState(t.Context(), state))
	defer s.End()
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	require.ErrorIs(t, state.WebSockets.Drain(ctx), context.Canceled)
	require.ErrorIs(t, s.Context().Err(), context.Canceled)
	s.End()
	require.NoError(t, state.WebSockets.Drain(t.Context()))
}
