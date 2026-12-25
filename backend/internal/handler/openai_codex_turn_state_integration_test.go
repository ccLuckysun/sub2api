//go:build unit

package handler

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/monitoring"
	"github.com/Wei-Shaw/sub2api/internal/server/middleware"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/testutil"
	"github.com/stretchr/testify/require"
	"github.com/tidwall/gjson"
)

const codexStateHeader = "X-Codex-Turn-State"

type codexTurnAttempt struct {
	account int64
	headers http.Header
	key     string
}

// Only the HTTP transport is scripted. Each request goes through the same
// handler and gateway, including account selection, conversion and failover.
type codexTurnUpstream struct {
	service.HTTPUpstream
	attempts    []codexTurnAttempt
	failAt      int
	keepaliveAt int
	metrics     *monitoring.OpsMetrics
}

func (u *codexTurnUpstream) Do(req *http.Request, _ string, accountID int64, _ int) (*http.Response, error) {
	if req.URL.String() != "https://chatgpt.com/backend-api/codex/responses" {
		return nil, fmt.Errorf("unexpected Codex target %s", req.URL)
	}
	body, err := io.ReadAll(req.Body)
	if err != nil {
		return nil, err
	}
	u.attempts = append(u.attempts, codexTurnAttempt{
		account: accountID, headers: req.Header.Clone(), key: gjson.GetBytes(body, "prompt_cache_key").String(),
	})
	call := len(u.attempts)
	if call == u.failAt {
		resp := astra403()
		resp.Header.Set(codexStateHeader, "discarded-state")
		return resp, nil
	}
	// Supply both streaming text and the final output consumed by buffered clients.
	const events = preContentHandlerCreated +
		`data: {"type":"response.output_text.delta","output_index":0,"content_index":0,"delta":"turn-ok"}` + "\n\n" +
		`data: {"type":"response.completed","response":{"id":"resp_pc","object":"response","model":"gpt-5.4","status":"completed","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"turn-ok"}]}],"usage":{"input_tokens":3,"output_tokens":4,"total_tokens":7}}}` + "\n\n"
	resp := preContentSSEResponse(io.NopCloser(strings.NewReader(events)))
	if call == u.keepaliveAt {
		// Delay even response.created so no semantic chunk precedes the heartbeat.
		reader, writer := io.Pipe()
		resp.Body = reader
		time.AfterFunc(1500*time.Millisecond, func() {
			defer writer.Close()
			_, _ = io.WriteString(writer, events)
		})
	}
	resp.Header.Set(codexStateHeader, fmt.Sprintf("state-%d", call))
	return resp, nil
}

func newCodexTurnRouter(t *testing.T, upstream *codexTurnUpstream) *gin.Engine {
	t.Helper()
	gin.SetMode(gin.TestMode)
	accounts := preContentAccounts(2)
	for i := range accounts {
		a := &accounts[i]
		a.Type = service.AccountTypeOAuth
		a.Name = fmt.Sprintf("codex-%d", i)
		a.Concurrency = 0
		a.Credentials = map[string]any{"access_token": fmt.Sprintf("fixture-%d", i), "chatgpt_account_id": a.Name}
	}
	cfg := &config.Config{RunMode: config.RunModeSimple}
	cfg.Gateway.MaxAccountSwitches = 2
	if upstream.keepaliveAt != 0 {
		cfg.Gateway.StreamKeepaliveInterval = 1
	}
	billing := service.NewBillingCacheService(nil, nil, nil, nil, nil, nil, cfg, nil)
	t.Cleanup(billing.Stop)
	gateway := service.NewOpenAIGatewayService(
		openAIImagesFailoverAccountRepo{accounts: accounts}, &openAIWSUsageHandlerUsageLogRepoStub{}, nil, nil, nil, nil, nil, cfg,
		nil, nil, service.NewBillingService(cfg, nil), nil, billing, upstream, &service.DeferredService{}, nil, nil, nil, nil, nil, nil, nil,
	)
	h := NewOpenAIGatewayHandler(gateway, service.NewConcurrencyService(nil), billing, &service.APIKeyService{}, nil, nil, nil, nil, cfg)
	groupID := int64(123)
	key := &service.APIKey{
		ID: 99, GroupID: &groupID, User: &service.User{ID: 100, Status: service.StatusActive},
		Group: &service.Group{ID: groupID, Platform: service.PlatformOpenAI, Status: service.StatusActive, AllowMessagesDispatch: true},
	}
	router := gin.New()
	router.Use(func(c *gin.Context) {
		if upstream.metrics != nil {
			ctx, rec := monitoring.BeginGatewayRequest(c.Request.Context(), c.Request.URL.Path, upstream.metrics)
			c.Request = c.Request.WithContext(ctx)
			defer func() { rec.Finalize(monitoring.FinalizeInput{Status: c.Writer.Status()}) }()
		}
		c.Set(string(middleware.ContextKeyAPIKey), key)
		c.Set(string(middleware.ContextKeyUser), middleware.AuthSubject{UserID: key.User.ID})
		c.Next()
	})
	router.POST("/v1/messages", h.Messages)
	router.POST("/v1/responses", h.Responses)
	router.POST("/v1/chat/completions", h.ChatCompletions)
	return router
}

type codexTurnInput struct {
	session, conversation, state string
	stream, followup, trailer    bool
}

func postCodexTurn(t *testing.T, router *gin.Engine, path string, turn codexTurnInput) http.Header {
	t.Helper()
	messages := []map[string]string{{"role": "user", "content": "hello"}}
	if turn.followup {
		messages = append(messages, map[string]string{"role": "assistant", "content": "turn-ok"}, map[string]string{"role": "user", "content": "continue"})
	}
	payload := gin.H{"model": "gpt-5.4", "stream": turn.stream}
	if path == "/v1/responses" {
		payload["input"] = messages
		payload["prompt_cache_key"] = turn.session
	} else {
		payload["messages"] = messages
		payload["max_tokens"] = 128
	}
	body, err := json.Marshal(payload)
	require.NoError(t, err)
	req := httptest.NewRequest(http.MethodPost, path, bytes.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("session_id", turn.session)
	if turn.conversation != "" {
		req.Header.Set("conversation_id", turn.conversation)
	}
	if turn.state != "" {
		req.Header.Set(codexStateHeader, turn.state)
	}
	rec := httptest.NewRecorder()
	router.ServeHTTP(rec, req)
	require.Equal(t, http.StatusOK, rec.Code, rec.Body.String())
	require.Contains(t, rec.Body.String(), "turn-ok")
	if turn.stream {
		require.Contains(t, rec.Header().Get("Content-Type"), "text/event-stream")
	} else {
		require.True(t, json.Valid(rec.Body.Bytes()))
	}
	result := rec.Result()
	if turn.trailer {
		require.True(t, strings.HasPrefix(rec.Body.String(), ":\n\n"), rec.Body.String())
		require.Empty(t, result.Header.Values(codexStateHeader))
		require.Contains(t, result.Header.Values("Trailer"), codexStateHeader)
		return result.Trailer
	}
	require.Empty(t, result.Trailer.Values(codexStateHeader))
	return result.Header
}

func TestCodexOAuthMessagesTurnStateReplay(t *testing.T) {
	upstream := &codexTurnUpstream{failAt: 3}
	router := newCodexTurnRouter(t, upstream)
	postCodexTurn(t, router, "/v1/messages", codexTurnInput{session: "thread-a"})
	postCodexTurn(t, router, "/v1/messages", codexTurnInput{session: "thread-b", conversation: "thread-b", stream: true})
	postCodexTurn(t, router, "/v1/messages", codexTurnInput{session: "thread-a", stream: true, followup: true})
	require.Len(t, upstream.attempts, 4)
	first, other, replay, backup := upstream.attempts[0], upstream.attempts[1], upstream.attempts[2], upstream.attempts[3]
	require.Equal(t, first.account, other.account)
	require.Equal(t, first.account, replay.account)
	require.NotEqual(t, first.account, backup.account)
	require.Empty(t, first.headers.Values(codexStateHeader))
	require.Empty(t, other.headers.Values(codexStateHeader))
	require.Equal(t, []string{"state-1"}, replay.headers.Values(codexStateHeader))
	require.Empty(t, backup.headers.Values(codexStateHeader))
	require.Equal(t, first.headers.Get("session_id"), replay.headers.Get("session_id"))
	require.NotEqual(t, first.headers.Get("session_id"), other.headers.Get("session_id"))
	require.NotEqual(t, first.headers.Get("session_id"), backup.headers.Get("session_id"))
	for _, attempt := range upstream.attempts {
		require.NoError(t, uuid.Validate(attempt.headers.Get("session_id")))
	}
	require.Equal(t, other.headers.Get("session_id"), other.headers.Get("conversation_id"))
	for _, attempt := range []codexTurnAttempt{first, replay, backup} {
		require.Empty(t, attempt.headers.Values("conversation_id"))
	}
}

func TestCodexOAuthResponsesTurnStateFailover(t *testing.T) {
	upstream := &codexTurnUpstream{failAt: 2}
	router := newCodexTurnRouter(t, upstream)
	first := postCodexTurn(t, router, "/v1/responses", codexTurnInput{session: "thread-a", stream: true})
	require.Equal(t, []string{"state-1"}, first.Values(codexStateHeader))
	last := postCodexTurn(t, router, "/v1/responses", codexTurnInput{session: "thread-a", state: first.Get(codexStateHeader), followup: true})
	require.Equal(t, []string{"state-3"}, last.Values(codexStateHeader))
	require.Len(t, upstream.attempts, 3)
	initial, retry, backup := upstream.attempts[0], upstream.attempts[1], upstream.attempts[2]
	require.Equal(t, initial.account, retry.account)
	require.NotEqual(t, retry.account, backup.account)
	require.Empty(t, initial.headers.Values(codexStateHeader))
	require.Equal(t, []string{"state-1"}, retry.headers.Values(codexStateHeader))
	require.Empty(t, backup.headers.Values(codexStateHeader))
	for _, attempt := range upstream.attempts {
		require.Regexp(t, "^[0-9a-f]{16}$", attempt.headers.Get("session_id"))
		require.Equal(t, attempt.headers.Get("session_id"), attempt.headers.Get("conversation_id"))
	}
	require.Equal(t, initial.headers.Get("session_id"), retry.headers.Get("session_id"))
	require.NotEqual(t, initial.headers.Get("session_id"), backup.headers.Get("session_id"))
}

func TestCodexOAuthChatCacheSessionIsolation(t *testing.T) {
	upstream := &codexTurnUpstream{}
	router := newCodexTurnRouter(t, upstream)
	postCodexTurn(t, router, "/v1/chat/completions", codexTurnInput{session: "thread-a"})
	postCodexTurn(t, router, "/v1/chat/completions", codexTurnInput{session: "thread-b", state: "client-state"})
	postCodexTurn(t, router, "/v1/chat/completions", codexTurnInput{session: "thread-a", stream: true, followup: true})
	require.Len(t, upstream.attempts, 3)
	first, other, next := upstream.attempts[0], upstream.attempts[1], upstream.attempts[2]
	require.Equal(t, []string{"client-state"}, other.headers.Values(codexStateHeader))
	require.Equal(t, []string{"state-1"}, next.headers.Values(codexStateHeader))
	for _, attempt := range upstream.attempts {
		require.Equal(t, first.account, attempt.account)
		require.NoError(t, uuid.Validate(attempt.headers.Get("session_id")))
		require.Equal(t, attempt.key, attempt.headers.Get("session_id"))
	}
	require.Equal(t, first.key, next.key)
	require.NotEqual(t, first.key, other.key)
	require.Equal(t, first.headers.Get("session_id"), next.headers.Get("session_id"))
	require.NotEqual(t, first.headers.Get("session_id"), other.headers.Get("session_id"))
}

func TestCodexOAuthChatTurnStateFailover(t *testing.T) {
	const path = "/v1/chat/completions"
	for _, tc := range []struct {
		name            string
		stream, trailer bool
		conversation    string
	}{
		{"buffered", false, false, ""},
		{"buffered-with-conversation", false, false, "client-conversation"},
		{"stream", true, false, ""},
		{"stream-with-conversation", true, false, "client-conversation"},
		{"keepalive", true, true, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			metrics, err := monitoring.NewOpsMetrics(prometheus.NewPedanticRegistry())
			require.NoError(t, err)
			upstream := &codexTurnUpstream{failAt: 3, metrics: metrics}
			if tc.trailer {
				upstream.keepaliveAt = 1
			}
			router := newCodexTurnRouter(t, upstream)
			turn := codexTurnInput{session: "thread-a", conversation: tc.conversation, stream: tc.stream, trailer: tc.trailer}
			first := postCodexTurn(t, router, path, turn)
			require.Equal(t, []string{"state-1"}, first.Values(codexStateHeader))
			turn.followup, turn.trailer = true, false
			second := postCodexTurn(t, router, path, turn)
			require.Equal(t, []string{"state-2"}, second.Values(codexStateHeader))
			turn.state = second.Get(codexStateHeader)
			last := postCodexTurn(t, router, path, turn)
			require.Equal(t, []string{"state-4"}, last.Values(codexStateHeader))
			require.Len(t, upstream.attempts, 4)
			initial, replay, rejected, backup := upstream.attempts[0], upstream.attempts[1], upstream.attempts[2], upstream.attempts[3]
			require.Empty(t, initial.headers.Values(codexStateHeader))
			require.Equal(t, []string{"state-1"}, replay.headers.Values(codexStateHeader))
			require.Equal(t, []string{"state-2"}, rejected.headers.Values(codexStateHeader))
			require.Empty(t, backup.headers.Values(codexStateHeader))
			require.Equal(t, initial.account, replay.account)
			require.Equal(t, initial.account, rejected.account)
			require.NotEqual(t, initial.account, backup.account)
			require.Equal(t, initial.key, replay.key)
			require.Equal(t, initial.key, rejected.key)
			require.NotEqual(t, initial.key, backup.key)
			for _, a := range upstream.attempts {
				require.NoError(t, uuid.Validate(a.key))
				require.Equal(t, []string{a.key}, a.headers.Values("session_id"))
				if tc.conversation == "" {
					require.Empty(t, a.headers.Values("conversation_id"))
				} else {
					require.Equal(t, []string{a.key}, a.headers.Values("conversation_id"))
				}
			}
			for action, want := range map[string]int{"missing": 1, "replayed": 2, "stripped_mismatch": 1, "captured": 3} {
				require.EqualValues(t, want, testutil.ToFloat64(metrics.CodexTurnStateEvents.WithLabelValues("chat", action)), action)
			}
		})
	}
}
