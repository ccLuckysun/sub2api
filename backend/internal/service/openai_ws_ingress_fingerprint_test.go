//go:build unit

package service

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/monitoring"
	coderws "github.com/coder/websocket"
	"github.com/gin-gonic/gin"
	"github.com/stretchr/testify/require"
	"github.com/tidwall/gjson"
)

// Native pool writes JSON, whereas passthrough writes frames. Capture both
// with the same upstream and release each response only after its request.
type wsFingerprintUpstream struct {
	*stagedPassthroughConn
	headers, handshake http.Header
	dialErr            error
}

func (u *wsFingerprintUpstream) Dial(_ context.Context, _ string, headers http.Header, _ string) (openAIWSClientConn, int, http.Header, error) {
	u.headers = headers.Clone()
	if u.dialErr != nil {
		return nil, http.StatusBadGateway, u.handshake, u.dialErr
	}
	return u, http.StatusSwitchingProtocols, u.handshake, nil
}

func (u *wsFingerprintUpstream) WriteJSON(ctx context.Context, value any) error {
	raw, err := json.Marshal(value)
	if err != nil {
		return err
	}
	return u.WriteFrame(ctx, coderws.MessageText, raw)
}

func TestOpenAIWSIngressFingerprintAndTurnState(t *testing.T) {
	for _, route := range []string{OpenAIWSIngressModeCtxPool, OpenAIWSIngressModePassthrough} {
		for _, mode := range []string{"device", "session", "off"} {
			t.Run(route+"/"+mode, func(t *testing.T) {
				cfg := newOpenAIWSExecutionScopeTestConfig()
				cfg.Gateway.OpenAIWS.ModeRouterV2Enabled = true
				account := newTestOAuthAccount(8001, map[string]any{
					"openai_oauth_responses_websockets_v2_mode": route,
					codexFingerprintModeExtraKey:                mode,
				})
				account.Concurrency = 1
				cache := newSharedTurnCache(t)
				upstream := &wsFingerprintUpstream{stagedPassthroughConn: newStagedPassthroughConn(), handshake: http.Header{}}
				if mode != "off" {
					upstream.handshake.Set(openAIWSTurnStateHeader, "opaque-state")
				}
				svc := &OpenAIGatewayService{cfg: cfg, cache: cache, openaiWSResolver: NewOpenAIWSProtocolResolver(cfg), toolCorrector: NewCodexToolCorrector()}
				if route == OpenAIWSIngressModePassthrough {
					svc.openaiWSPassthroughDialer = upstream
				} else {
					svc.openaiWSPool = newOpenAIWSConnPool(cfg)
					svc.openaiWSPool.setClientDialerForTest(upstream)
					defer svc.openaiWSPool.Close()
				}
				old := newTestOAuthAccount(8000, map[string]any{codexFingerprintModeExtraKey: "full", codexFingerprintSeedExtraKey: "22222222-2222-4222-8222-222222222222"})
				var c *gin.Context
				metrics := newTurnStateMetrics(t)
				ctx := monitoring.WithOpsTurnFactory(t.Context(), metrics, "/v1/responses")
				server, done := startPassthroughLifecycleServerWithHooks(t, ctx, svc, account, func(g *gin.Context) *OpenAIWSIngressHooks {
					c = g
					c.Set("api_key", &APIKey{ID: 21})
					c.Request.Header.Set("x-codex-installation-id", "client-install")
					c.Request.Header.Set(openAIWSTurnMetadataHeader, `{"installation_id":"client-install","sandbox":"keep"}`)
					if mode != "session" {
						c.Request.Header.Set("session-id", "client-session")
					}
					if mode != "off" {
						c.Request.Header.Set(openAIWSTurnStateHeader, "client-echo")
					}
					if mode == "device" {
						svc.saveOpenAICodexTurnStateOrigin(c, old)
					}
					// Simulate a prior failover attempt on the same gin context.
					stageOpenAIWSFingerprint(c, old)
					c.Set(openAIWSIngressSessionHashContextKey, "previous-scope")
					return nil
				})
				defer server.Close()
				frame := func(turn int) string {
					return fmt.Sprintf(`{"type":"response.create","model":"gpt-5.1","input":[{"role":"user","content":"hello"}],"prompt_cache_key":"body-%[1]d","client_metadata":{"session_id":"body-%[1]d","thread_id":"client-thread","x-codex-installation-id":"client-install","x-codex-turn-metadata":"{\"installation_id\":\"client-install\",\"sandbox\":\"keep\"}"}}`, turn)
				}
				client := dialPassthroughLifecycleClientWithPayload(t, server, frame(1))
				defer client.CloseNow()
				var bodies [][]byte
				for turn := 1; turn <= 2; turn++ {
					if turn > 1 {
						writeOpenAIWSExecutionScopeRequest(t, client, frame(turn))
					}
					bodies = append(bodies, requirePassthroughUpstreamWrite(t, upstream.stagedPassthroughConn, 3*time.Second))
					upstream.Send(fmt.Sprintf(`{"type":"response.completed","response":{"id":"resp_fp_%d","model":"gpt-5.1","usage":{"input_tokens":1,"output_tokens":1}}}`, turn))
					event, err := readPassthroughLifecycleFrame(t, client, 3*time.Second)
					require.NoError(t, err)
					require.Equal(t, "response.completed", gjson.GetBytes(event, "type").String())
					require.NotContains(t, string(event), "opaque-state")
				}
				_ = client.Close(coderws.StatusNormalClosure, "done")
				select {
				case err := <-done:
					if err != nil {
						require.Contains(t, err.Error(), "StatusNormalClosure")
					}
				case <-time.After(5 * time.Second):
					t.Fatal("websocket did not close")
				}

				// Two turns share one dial, even when turn two prepares new headers.
				switch mode {
				case "device":
					require.Empty(t, upstream.headers.Get(openAIWSTurnStateHeader))
					requireTurnStateEvents(t, metrics, "responses", map[string]int{"stripped_mismatch": 1, "captured": 1})
				case "session":
					require.Equal(t, "client-echo", upstream.headers.Get(openAIWSTurnStateHeader))
					requireTurnStateEvents(t, metrics, "responses", map[string]int{"replayed": 1, "captured": 1})
				case "off":
					requireTurnStateEvents(t, metrics, "responses", map[string]int{"missing": 1})
				}
				ids := stagedCodexFingerprintIDs(c, account)
				installation := "client-install"
				if mode == "off" {
					value, ok := c.Get(codexFingerprintIDsContextKey)
					require.True(t, ok)
					require.Nil(t, value, "off must clear the slot, even for a different prior account")
					require.Empty(t, cache.origins)
				} else {
					require.NotNil(t, ids)
					require.Equal(t, codexFingerprintMode(mode), ids.mode)
					installation = resolveConvergedInstallationID(account, testCodexFingerprintSeed)
					require.Equal(t, installation, ids.installationID)
					require.Equal(t, installation, gjson.Get(upstream.headers.Get(openAIWSTurnMetadataHeader), "installation_id").String())
				}
				require.Equal(t, installation, upstream.headers.Get("x-codex-installation-id"))
				for i, body := range bodies {
					meta := gjson.GetBytes(body, "client_metadata")
					require.Equal(t, installation, meta.Get("x-codex-installation-id").String())
					embedded := meta.Get(openAIWSTurnMetadataHeader).String()
					require.Equal(t, installation, gjson.Get(embedded, "installation_id").String())
					require.Equal(t, "keep", gjson.Get(embedded, "sandbox").String())
					if mode == "session" {
						require.NotEmpty(t, ids.turnID)
						require.Equal(t, ids.turnID, meta.Get("turn_id").String())
						require.Equal(t, ids.turnID, gjson.Get(upstream.headers.Get(openAIWSTurnMetadataHeader), "turn_id").String())
						wantKey := ids.sessionID
						if i > 0 {
							wantKey = scopeCodexAccountIdentityValue(account, 21, "session", "body-2")
						}
						require.Equal(t, wantKey, gjson.GetBytes(body, "prompt_cache_key").String(), "a child session keeps its own scoped key")
						require.Equal(t, ids.sessionID, upstream.headers.Get("session_id"))
					} else {
						session := scopeCodexAccountIdentityValue(account, 21, "session", fmt.Sprintf("body-%d", i+1))
						require.Equal(t, session, meta.Get("session_id").String())
						require.Equal(t, session, gjson.GetBytes(body, "prompt_cache_key").String())
						require.False(t, meta.Get("turn_id").Exists())
					}
				}
				if mode == "off" {
					return
				}
				scope, _ := resolveOpenAIWSExecutionScope(c, []byte(frame(1)), 21)
				require.NotEmpty(t, scope)
				require.Equal(t, scope, c.GetString(openAIWSIngressSessionHashContextKey))
				require.Equal(t, account.ID, cache.origins[openAICodexTurnStateSeed(c)])
				require.Empty(t, c.Writer.Header().Get(openAIWSTurnStateHeader))
				reader := &OpenAIGatewayService{cache: cache}
				for _, target := range []*Account{old, account} {
					headers, _, err := reader.buildOpenAIWSHeaders(t.Context(), c, target, "token", OpenAIWSProtocolDecision{}, false, "opaque-state", "", "", "", "")
					require.NoError(t, err)
					require.Equal(t, target.ID == account.ID, headers.Get(openAIWSTurnStateHeader) == "opaque-state")
				}
			})
		}
	}
}

func TestOpenAIWSPassthroughFailedHandshakeDoesNotRecordTurnState(t *testing.T) {
	cfg := newOpenAIWSExecutionScopeTestConfig()
	c, _ := newTurnStateTestContext(t, 21, "session")
	account := newTestOAuthAccount(8002, map[string]any{codexFingerprintModeExtraKey: "device"})
	upstream := &wsFingerprintUpstream{handshake: http.Header{}, dialErr: errors.New("dial failed")}
	upstream.handshake.Set(openAIWSTurnStateHeader, "uncommitted")
	svc := &OpenAIGatewayService{cfg: cfg, openaiWSPassthroughDialer: upstream}
	first := []byte(`{"type":"response.create","model":"gpt-5.1","input":[]}`)
	metrics := newTurnStateMetrics(t)
	ctx := monitoring.WithOpsTurnFactory(t.Context(), metrics, "/v1/responses")
	err := svc.proxyResponsesWebSocketV2Passthrough(ctx, c, &coderws.Conn{}, account, "token", first, nil, OpenAIWSProtocolDecision{})
	require.Error(t, err)
	require.NotNil(t, stagedCodexFingerprintIDs(c, account))
	require.Zero(t, svc.openaiCodexTurnStateWrites.Load())
	requireTurnStateEvents(t, metrics, "responses", map[string]int{"missing": 1})
	require.NotEmpty(t, strings.TrimSpace(upstream.headers.Get("x-codex-installation-id")))
	// A subsequent attempt that fails validation must clear the old IDs too.
	off := newTestOAuthAccount(8003, nil)
	err = svc.proxyResponsesWebSocketV2Passthrough(t.Context(), c, &coderws.Conn{}, off, "", first, nil, OpenAIWSProtocolDecision{})
	require.Error(t, err)
	require.Nil(t, stagedCodexFingerprintIDs(c, account))
}

func TestOpenAIWSPassthroughFingerprintControlFrames(t *testing.T) {
	cfg := newOpenAIWSExecutionScopeTestConfig()
	cfg.Gateway.OpenAIWS.ModeRouterV2Enabled = true
	account := newTestOAuthAccount(8050, map[string]any{
		"openai_oauth_responses_websockets_v2_mode": OpenAIWSIngressModePassthrough,
		codexFingerprintModeExtraKey:                "full",
	})
	account.Concurrency = 1
	upstream := newStagedPassthroughConn()
	svc := newPassthroughLifecycleService(cfg, upstream)
	server, done := startPassthroughLifecycleServer(t, t.Context(), svc, account)
	defer server.Close()
	const update = `{"type":"session.update","session":{"model":"gpt-5.1"},"client_metadata":{"x-codex-installation-id":"old","x-codex-turn-metadata":"{\"installation_id\":\"old\",\"sandbox\":\"keep\"}"}}`
	client := dialPassthroughLifecycleClientWithPayload(t, server, update)
	defer client.CloseNow()
	for i := range 2 {
		if i != 0 {
			// The relay starts reading follow-up frames after the first
			// upstream response has reached the client.
			upstream.Send(`{"type":"session.updated"}`)
			_, err := readPassthroughLifecycleFrame(t, client, 3*time.Second)
			require.NoError(t, err)
			writeOpenAIWSExecutionScopeRequest(t, client, update)
		}
		body := requirePassthroughUpstreamWrite(t, upstream, 3*time.Second)
		meta := gjson.GetBytes(body, "client_metadata")
		require.Len(t, meta.Map(), 2)
		id := resolveConvergedInstallationID(account, testCodexFingerprintSeed)
		require.Equal(t, id, meta.Get("x-codex-installation-id").String())
		embedded := gjson.Parse(meta.Get(openAIWSTurnMetadataHeader).String())
		require.Len(t, embedded.Map(), 2)
		require.Equal(t, id, embedded.Get("installation_id").String())
		require.Equal(t, "keep", embedded.Get("sandbox").String())
	}
	const item = `{"type":"conversation.item.create","item":{"type":"message"}}`
	writeOpenAIWSExecutionScopeRequest(t, client, item)
	require.JSONEq(t, item, string(requirePassthroughUpstreamWrite(t, upstream, 3*time.Second)))
	_ = client.Close(coderws.StatusNormalClosure, "done")
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("passthrough did not close")
	}
}

func TestOpenAIWSFingerprintProtectsChildSessions(t *testing.T) {
	account := newTestOAuthAccount(8051, map[string]any{codexFingerprintModeExtraKey: "session"})
	ids := stageOpenAIWSFingerprint(nil, account)
	for _, tc := range []struct{ session, key, want string }{
		{"root", "root", ids.sessionID},
		{"child-a", "child-a", "child-a"},
		{"child-b", "child-b", "child-b"},
		{"child-b", "root", "root"},
		{"root", "explicit", "explicit"},
		{"root", "root", ids.sessionID},
	} {
		raw := []byte(fmt.Sprintf(`{"type":"response.create","client_metadata":{"session_id":%q},"prompt_cache_key":%q}`, tc.session, tc.key))
		body, err := applyOpenAIWSFingerprint(raw, ids)
		require.NoError(t, err)
		require.Equal(t, tc.want, gjson.GetBytes(body, "prompt_cache_key").String())
	}
}
