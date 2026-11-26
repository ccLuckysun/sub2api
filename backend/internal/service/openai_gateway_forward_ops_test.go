package service

import (
	"context"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/monitoring"
	pluginv1 "github.com/Wei-Shaw/sub2api/pkg/pluginapi/v1"
	coderws "github.com/coder/websocket"
	"github.com/gin-gonic/gin"
	hcplugin "github.com/hashicorp/go-plugin"
	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/testutil"
	"github.com/stretchr/testify/require"
	"google.golang.org/grpc/test/bufconn"
)

const responsesOpsJSON = `{"id":"resp_fixed","object":"response","model":"gpt-4o","status":"completed","output":[{"type":"message","id":"msg_fixed","role":"assistant","content":[{"type":"output_text","text":"ok"}]}],"usage":{"input_tokens":11,"output_tokens":5,"total_tokens":16}}`
const responsesOpsSSE = "data: {\"type\":\"response.output_text.delta\",\"response_id\":\"resp_fixed\",\"delta\":\"ok\"}\n\ndata: {\"type\":\"response.completed\",\"response\":" + responsesOpsJSON + "}\n\ndata: [DONE]\n\n"

type responsesOpsPlugin struct {
	pluginv1.UnimplementedTransportPluginServer
	mu       sync.Mutex
	status   int
	payload  string
	requests []forwardOpsSnapshot
}

func (p *responsesOpsPlugin) Forward(stream pluginv1.TransportPlugin_ForwardServer) error {
	var body strings.Builder
	var headers http.Header
	for {
		frame, err := stream.Recv()
		if err != nil {
			return err
		}
		if start := frame.GetStart(); start != nil {
			headers = headersFromPlugin(start.Headers)
		}
		body.Write(frame.GetBodyChunk())
		if frame.GetBodyEnd() {
			break
		}
	}
	p.mu.Lock()
	p.requests = append(p.requests, forwardOpsSnapshot{body.String(), headers})
	p.mu.Unlock()
	if p.payload == "@headers_timeout" {
		return stream.Send(&pluginv1.ForwardResponse{Frame: &pluginv1.ForwardResponse_Error{Error: &pluginv1.ForwardResponseError{Code: "UPSTREAM_TIMEOUT", Message: "net/http: timeout awaiting response headers", RequestSent: true}}})
	}
	if err := stream.Send(&pluginv1.ForwardResponse{Frame: &pluginv1.ForwardResponse_Start{Start: &pluginv1.ForwardResponseStart{StatusCode: int32(p.status), Headers: headersToPlugin(http.Header{"Content-Type": []string{"text/event-stream"}})}}}); err != nil {
		return err
	}
	if err := stream.Send(&pluginv1.ForwardResponse{Frame: &pluginv1.ForwardResponse_BodyChunk{BodyChunk: []byte(p.payload)}}); err != nil {
		return err
	}
	return stream.Send(&pluginv1.ForwardResponse{Frame: &pluginv1.ForwardResponse_End{End: &pluginv1.ForwardResponseEnd{}}})
}
func newResponsesOpsPlugin(t *testing.T, status int, payload string) (*PluginManager, *responsesOpsPlugin) {
	t.Helper()
	impl := &responsesOpsPlugin{status: status, payload: payload}
	api := dispenseTransportClient(t, impl)
	runtime := &pluginRuntime{client: hcplugin.NewClient(&hcplugin.ClientConfig{}), api: api, done: make(chan struct{})}
	manager := &PluginManager{}
	manager.route.Store(&pluginRoute{pluginID: 1, rolloutPercent: 100, runtime: runtime})
	return manager, impl
}

func TestOpenAIResponsesOpsMatrix(t *testing.T) {
	gin.SetMode(gin.TestMode)
	resetGatewayForwardingSettingsCacheForTest(t)
	for _, path := range []string{"native", "passthrough", "plugin", "plugin_false"} {
		for _, scenario := range []string{"200", "SSE", "json_write_abort", "json_write_reset", "429", "500", "timeout", "read_timeout", "abort", "build_failure", "sse_error", "rejected_field_retry"} {
			if path == "plugin" && (scenario == "read_timeout" || scenario == "rejected_field_retry" || scenario == "build_failure") {
				continue
			}
			t.Run(path+"/"+scenario, func(t *testing.T) {
				type snapshot struct {
					requests []forwardOpsSnapshot
					response string
					status   int
					headers  http.Header
					usage    *OpenAIUsage
					cost     *CostBreakdown
					failure  string
				}
				var baseline snapshot
				for _, enabled := range []bool{false, true} {
					reg := prometheus.NewRegistry()
					metrics, e := monitoring.NewOpsMetrics(reg)
					require.NoError(t, e)
					entryBefore := time.Now()
					ctx := context.Background()
					var rec *monitoring.OpsRecorder
					stream := scenario == "SSE" || scenario == "abort" || scenario == "sse_error"
					input := fmt.Sprintf(`{"model":"gpt-4o","stream":%t,"instructions":"test","input":"hello"}`, stream)
					if scenario == "rejected_field_retry" {
						input = strings.TrimSuffix(input, "}") + `,"truncation":"auto"}`
					}
					if enabled {
						ctx, rec = monitoring.BeginGatewayRequest(ctx, "/v1/responses", metrics)
						rec.AttachMeta(monitoring.OpsRequestMeta{Model: "gpt-4o"})
						rec.MarkBodyRead(int64(len(input)), int64(len(input)), "complete")
						rec.AddBytes("req_decoded", int64(len(input)), "complete")
					}
					writer := httptest.NewRecorder()
					var w http.ResponseWriter = writer
					if scenario == "abort" || scenario == "json_write_abort" {
						w = &compatOpsFailWriter{writer}
					}
					if scenario == "json_write_reset" {
						w = &responsesOpsResetWriter{writer}
					}
					c, _ := gin.CreateTestContext(w)
					c.Request = httptest.NewRequest("POST", "/v1/responses", strings.NewReader(input)).WithContext(ctx)
					c.Request.Header.Set("User-Agent", "ops-contract-test")
					account := &Account{ID: 89, Name: "ops-openai", Platform: PlatformOpenAI, Type: AccountTypeAPIKey, Credentials: map[string]any{"api_key": "test-key", "base_url": "https://api.openai.com"}, Extra: map[string]any{"openai_responses_supported": true, "openai_passthrough": path == "passthrough"}, Concurrency: 1}
					status := 200
					payload := responsesOpsJSON
					if stream {
						payload = responsesOpsSSE
					}
					if scenario == "429" {
						status = 429
					}
					if scenario == "500" {
						status = 500
					}
					if status >= 400 {
						payload = `{"error":{"type":"api_error","message":"upstream error"}}`
					}
					if scenario == "sse_error" {
						payload = "data: {\"type\":\"response.failed\",\"response\":{\"id\":\"resp_fixed\",\"error\":{\"code\":\"api_error\",\"message\":\"failed\"}}}\n\n"
					}
					upstream := &forwardOpsUpstream{responses: func(call int) *http.Response {
						responseStatus, responsePayload := status, payload
						if scenario == "rejected_field_retry" && call == 1 {
							responseStatus = 400
							responsePayload = `{"error":{"code":"unsupported_parameter","message":"Unsupported parameter: truncation.","param":"truncation"}}`
						}
						var body io.ReadCloser = io.NopCloser(strings.NewReader(responsePayload))
						if scenario == "read_timeout" {
							body = &streamReadCloser{err: os.ErrDeadlineExceeded}
						}
						return &http.Response{StatusCode: responseStatus, Header: http.Header{"Content-Type": []string{map[bool]string{true: "text/event-stream", false: "application/json"}[stream]}}, Body: body}
					}}
					if scenario == "timeout" {
						upstream.failure = &net.OpError{Op: "dial", Err: os.ErrDeadlineExceeded}
					}
					cfg := &config.Config{Gateway: config.GatewayConfig{MaxLineSize: defaultMaxLineSize}}
					svc := &OpenAIGatewayService{cfg: cfg, httpUpstream: upstream, rateLimitService: &RateLimitService{cfg: cfg, accountRepo: &forwardOpsAccountRepo{}}, deferredService: &DeferredService{}}
					svc.billingService = NewBillingService(cfg, nil)
					var plugin *responsesOpsPlugin
					if path == "plugin" {
						account.Type = AccountTypeOAuth
						account.Credentials = map[string]any{"access_token": "test-token", "chatgpt_account_id": "test-account"}
						pluginPayload := payload
						if scenario == "timeout" {
							pluginPayload = "@headers_timeout"
						}
						svc.pluginManager, plugin = newResponsesOpsPlugin(t, status, pluginPayload)
					}
					if path == "plugin_false" {
						svc.pluginManager = &PluginManager{}
					}
					if scenario == "build_failure" {
						account.Credentials["base_url"] = "://bad-url"
						if path == "plugin" {
							continue
						}
					}
					forwardBefore := time.Now()
					result, err := svc.Forward(ctx, c, account, []byte(input))
					if scenario == "json_write_abort" || scenario == "json_write_reset" {
						require.NoError(t, err, "business return remains successful")
						require.NotNil(t, result)
						require.NoError(t, c.Request.Context().Err(), "client ctx has not canceled")
						require.NotEmpty(t, c.Errors, "Gin records the failed JSON/Data write")
					}
					terminalAfter := time.Now()
					requests := upstream.requests
					if plugin != nil {
						require.Empty(t, upstream.requests, "handled plugin must bypass repository")
						plugin.mu.Lock()
						requests = append([]forwardOpsSnapshot(nil), plugin.requests...)
						plugin.mu.Unlock()
					}
					got := snapshot{requests: requests, response: compatOpsNormalizeTimestamps(writer.Body.String()), status: writer.Code, headers: writer.Header().Clone()}
					if err != nil {
						got.failure = err.Error()
					}
					if result != nil {
						usage := result.Usage
						got.usage = &usage
						price := 0.000001
						group := &Group{ID: 1, Platform: PlatformOpenAI, ModelPricing: []ChannelModelPricing{{Models: []string{result.Model}, BillingMode: BillingModeToken, InputPrice: &price, OutputPrice: &price}}}
						got.cost, e = svc.billingService.CalculateTokenCostForRequest(TokenCostRequest{Ctx: ctx, Model: result.Model, Group: group, Tokens: UsageTokens{InputTokens: result.Usage.InputTokens, OutputTokens: result.Usage.OutputTokens}, RateMultiplier: 1, Resolver: NewModelPricingResolver(nil, svc.billingService)})
						require.NoError(t, e)
					}
					if !enabled {
						baseline = got
						continue
					}
					require.Equal(t, baseline, got, "observation preserves request/response/SSE/error/usage/cost")
					count := 1.0
					if scenario == "build_failure" {
						count = 0
					}
					all := forwardOpsGather(t, reg)
					require.Equal(t, count, forwardOpsCounter(all, "sub2api_upstream_requests_total"), "Done before Finalize")
					rec.AddBytes("resp_downstream", int64(writer.Body.Len()), "complete")
					rec.Finalize(monitoring.FinalizeInput{Status: writer.Code})
					all = forwardOpsGather(t, reg)
					require.Equal(t, count, forwardOpsCounter(all, "sub2api_upstream_requests_total"))
					require.Equal(t, count, forwardOpsCounter(all, "sub2api_model_requests_total"))
					require.Equal(t, 1.0, forwardOpsCounter(all, "sub2api_gateway_requests_total"))
					wantResult, wantReason := "success", ""
					switch scenario {
					case "429":
						wantResult, wantReason = "upstream_error", "upstream_rate_limit"
					case "500":
						wantResult, wantReason = "upstream_error", "upstream_server_error"
					case "timeout":
						wantResult, wantReason = "timeout", "upstream_connect_timeout"
						if path == "plugin" {
							wantReason = "upstream_read_timeout"
						}
					case "read_timeout":
						wantResult, wantReason = "timeout", "upstream_read_timeout"
					case "abort", "json_write_abort", "json_write_reset":
						wantResult, wantReason = "client_abort", "client_abort_during_response"
					case "build_failure":
						wantResult, wantReason = "gateway_error", "unknown"
					case "sse_error":
						wantResult, wantReason = "upstream_error", "unknown"
					}
					require.Equal(t, wantResult, all["sub2api_gateway_requests_total"][0].labels["result"])
					require.Equal(t, wantReason, all["sub2api_gateway_requests_total"][0].labels["failure_reason"])
					ttft := uint64(0)
					for _, m := range all["sub2api_upstream_ttft_seconds"] {
						require.Equal(t, "responses", m.labels["endpoint_class"])
						require.Equal(t, "unknown", m.labels["account"])
						ttft += m.count
					}
					wantTTFT := uint64(0)
					if scenario == "200" || stream || scenario == "rejected_field_retry" || scenario == "json_write_abort" || scenario == "json_write_reset" {
						wantTTFT = 1
					}
					require.Equal(t, wantTTFT, ttft)
					wantPhysical := 1
					if scenario == "build_failure" {
						wantPhysical = 0
					}
					if scenario == "rejected_field_retry" {
						wantPhysical = 2
					}
					require.Len(t, requests, wantPhysical)
					if scenario == "rejected_field_retry" {
						require.NotEqual(t, requests[0].body, requests[1].body)
					}
					reqBytes := 0
					for _, r := range requests {
						reqBytes += len(r.body)
					}
					respBytes := len(payload)
					if scenario == "rejected_field_retry" {
						respBytes += len(`{"error":{"code":"unsupported_parameter","message":"Unsupported parameter: truncation.","param":"truncation"}}`)
					}
					if scenario == "timeout" || scenario == "read_timeout" || scenario == "build_failure" {
						respBytes = 0
					}
					bytes := map[string]float64{"in_wire": float64(len(input)), "req_decoded": float64(len(input)), "req_upstream": float64(reqBytes), "resp_upstream": float64(respBytes), "resp_downstream": float64(writer.Body.Len())}
					for _, m := range all["sub2api_transfer_bytes_total"] {
						require.Equal(t, bytes[m.labels["direction"]], m.counter, m.labels["direction"])
						delete(bytes, m.labels["direction"])
					}
					for dir, n := range bytes {
						require.Zero(t, n, dir)
					}
					phases := 0
					totalDuration := 0.0
					for _, m := range all["sub2api_request_phase_seconds"] {
						require.Equal(t, "responses", m.labels["endpoint_class"])
						if m.labels["phase"] != "headers_end" {
							phases++
							totalDuration += m.sum
							require.GreaterOrEqual(t, m.sum, 0.0)
							require.EqualValues(t, 1, m.count)
						}
					}
					require.Equal(t, "responses", all["sub2api_gateway_request_duration_seconds"][0].labels["endpoint_class"])
					content := all["sub2api_first_content_token_seconds"]
					if !stream {
						require.Empty(t, content)
					} else if scenario == "SSE" {
						require.Len(t, content, 1)
						require.Equal(t, "responses", content[0].labels["endpoint_class"])
						require.EqualValues(t, 1, content[0].count)
					}
					require.Equal(t, 6, phases)
					require.GreaterOrEqual(t, totalDuration, forwardBefore.Sub(entryBefore).Seconds()-.002)
					require.LessOrEqual(t, totalDuration, terminalAfter.Sub(entryBefore).Seconds()+.002)
					require.EqualValues(t, 1, all["sub2api_request_body_bytes"][0].count)
					outcome := "all_failed"
					if wantResult == "success" {
						outcome = "first_success"
					}
					require.Equal(t, outcome, all["sub2api_attempts_total"][0].labels["outcome"])
					t.Logf("M4/M5=%v result=%s/%s M11=%d req/resp=%d/%d", count, wantResult, wantReason, ttft, reqBytes, respBytes)
				}
			})
		}
	}
}

type responsesOpsCaptureUpstream struct {
	forwardOpsUpstream
	attempts []*monitoring.OpsAttempt
}

func (u *responsesOpsCaptureUpstream) Do(req *http.Request, proxy string, id int64, concurrency int) (*http.Response, error) {
	u.attempts = append(u.attempts, monitoring.AttemptFromContext(req.Context()))
	return u.forwardOpsUpstream.Do(req, proxy, id, concurrency)
}
func TestOpenAIResponsesOpsPerInvocation(t *testing.T) {
	for _, passthrough := range []bool{false, true} {
		t.Run(fmt.Sprint(passthrough), func(t *testing.T) {
			reg := prometheus.NewRegistry()
			metrics, err := monitoring.NewOpsMetrics(reg)
			require.NoError(t, err)
			ctx, rec := monitoring.BeginGatewayRequest(context.Background(), "/v1/responses", metrics)
			cfg := &config.Config{}
			upstream := &responsesOpsCaptureUpstream{forwardOpsUpstream: forwardOpsUpstream{responses: func(int) *http.Response {
				return &http.Response{StatusCode: 429, Header: http.Header{}, Body: io.NopCloser(strings.NewReader(`{"error":{"type":"rate_limit_error"}}`))}
			}}}
			svc := &OpenAIGatewayService{cfg: cfg, httpUpstream: upstream, rateLimitService: &RateLimitService{cfg: cfg, accountRepo: &forwardOpsAccountRepo{}}, deferredService: &DeferredService{}}
			account := &Account{ID: 89, Name: "ops", Platform: PlatformOpenAI, Type: AccountTypeAPIKey, Credentials: map[string]any{"api_key": "test", "base_url": "https://api.openai.com"}, Extra: map[string]any{"openai_responses_supported": true, "openai_passthrough": passthrough}}
			for i := 0; i < 2; i++ {
				c, _ := gin.CreateTestContext(httptest.NewRecorder())
				c.Request = httptest.NewRequest("POST", "/v1/responses", nil).WithContext(ctx)
				_, err = svc.Forward(ctx, c, account, []byte(`{"model":"gpt-4o","input":"hello"}`))
				require.Error(t, err)
				require.Len(t, upstream.attempts, i+1)
				require.NotNil(t, upstream.attempts[i])
				ctx = monitoring.WithAttempt(ctx, upstream.attempts[i])
			}
			require.NotSame(t, upstream.attempts[0], upstream.attempts[1])
			require.Equal(t, 2.0, forwardOpsCounter(forwardOpsGather(t, reg), "sub2api_upstream_requests_total"))
			rec.Finalize(monitoring.FinalizeInput{Status: 429})
			all := forwardOpsGather(t, reg)
			require.Equal(t, 2.0, forwardOpsCounter(all, "sub2api_upstream_requests_total"))
			require.Equal(t, 2.0, forwardOpsCounter(all, "sub2api_model_requests_total"))
			require.Equal(t, 1.0, forwardOpsCounter(all, "sub2api_gateway_requests_total"))
		})
	}
}

func TestOpenAIResponsesOpsPanicDoesNotPublishSuccess(t *testing.T) {
	reg := prometheus.NewRegistry()
	metrics, err := monitoring.NewOpsMetrics(reg)
	require.NoError(t, err)
	ctx, rec := monitoring.BeginGatewayRequest(context.Background(), "/v1/responses", metrics)
	cfg := &config.Config{}
	upstream := &forwardOpsUpstream{responses: func(int) *http.Response { panic("business transport panic") }}
	svc := &OpenAIGatewayService{cfg: cfg, httpUpstream: upstream}
	account := &Account{ID: 89, Name: "ops", Platform: PlatformOpenAI, Type: AccountTypeAPIKey, Credentials: map[string]any{"api_key": "test", "base_url": "https://api.openai.com"}, Extra: map[string]any{"openai_responses_supported": true}}
	c, _ := gin.CreateTestContext(httptest.NewRecorder())
	c.Request = httptest.NewRequest("POST", "/v1/responses", nil).WithContext(ctx)
	require.Panics(t, func() { _, _ = svc.Forward(ctx, c, account, []byte(`{"model":"gpt-4o","input":"hello"}`)) })
	require.Zero(t, forwardOpsCounter(forwardOpsGather(t, reg), "sub2api_upstream_requests_total"), "panic is left to Recovery/Finalize, never success Done")
	rec.Finalize(monitoring.FinalizeInput{Status: 500, Panic: true})
	all := forwardOpsGather(t, reg)
	require.Equal(t, "gateway_error", all["sub2api_gateway_requests_total"][0].labels["result"])
	require.Equal(t, "gateway_panic", all["sub2api_gateway_requests_total"][0].labels["failure_reason"])
	require.Empty(t, all["sub2api_upstream_ttft_seconds"])
}

type responsesOpsResetWriter struct{ *httptest.ResponseRecorder }

func (*responsesOpsResetWriter) Write([]byte) (int, error)       { return 0, syscall.ECONNRESET }
func (*responsesOpsResetWriter) WriteString(string) (int, error) { return 0, syscall.ECONNRESET }

func TestOpenAIResponsesOpsSemanticOutputTimeout(t *testing.T) {
	gin.SetMode(gin.TestMode)
	reg := prometheus.NewRegistry()
	metrics, err := monitoring.NewOpsMetrics(reg)
	require.NoError(t, err)
	ctx, rec := monitoring.BeginGatewayRequest(context.Background(), "/v1/responses", metrics)
	pr, pw := io.Pipe()
	defer pw.Close()
	// The transport returns headers immediately; the body blocks until the
	// semantic-output timer closes it. No payload bytes arrive before timeout.
	upstream := &forwardOpsUpstream{responses: func(int) *http.Response {
		return &http.Response{StatusCode: 200, Header: http.Header{"Content-Type": []string{"text/event-stream"}, "X-Request-Id": []string{"timeout-fixed"}}, Body: pr}
	}}
	cfg := &config.Config{Gateway: config.GatewayConfig{MaxLineSize: defaultMaxLineSize, OpenAIFirstOutputTimeoutSeconds: 1}}
	svc := &OpenAIGatewayService{cfg: cfg, httpUpstream: upstream}
	account := &Account{ID: 89, Name: "ops-timeout", Platform: PlatformOpenAI, Type: AccountTypeAPIKey, Credentials: map[string]any{"api_key": "test", "base_url": "https://api.openai.com"}, Extra: map[string]any{"openai_responses_supported": true}}
	w := httptest.NewRecorder()
	c, _ := gin.CreateTestContext(w)
	c.Request = httptest.NewRequest("POST", "/v1/responses", nil).WithContext(ctx)
	result, err := svc.Forward(ctx, c, account, []byte(`{"model":"gpt-5.5","stream":true,"reasoning":{"effort":"low"},"input":"hello"}`))
	require.Nil(t, result)
	var failover *UpstreamFailoverError
	require.ErrorAs(t, err, &failover)
	require.Equal(t, 504, failover.StatusCode, "business failover status is unchanged")
	require.Contains(t, string(failover.ResponseBody), "first_output_timeout")
	require.True(t, failover.SafeToFailoverAfterWrite)
	require.Empty(t, w.Body.String())
	require.NoError(t, c.Request.Context().Err(), "upstream timeout must not cancel client ctx")
	all := forwardOpsGather(t, reg)
	require.Equal(t, 1.0, forwardOpsCounter(all, "sub2api_upstream_requests_total"), "explicit timeout settlement before Finalize")
	require.Equal(t, "timeout", all["sub2api_upstream_requests_total"][0].labels["result"])
	require.Equal(t, "upstream_read_timeout", all["sub2api_upstream_requests_total"][0].labels["failure_reason"])
	require.Empty(t, all["sub2api_client_abort_total"])
	require.Empty(t, all["sub2api_upstream_ttft_seconds"])
	rec.Finalize(monitoring.FinalizeInput{Status: 504})
	all = forwardOpsGather(t, reg)
	require.Equal(t, 1.0, forwardOpsCounter(all, "sub2api_upstream_requests_total"))
	require.Equal(t, "timeout", all["sub2api_gateway_requests_total"][0].labels["result"])
	require.Equal(t, "upstream_read_timeout", all["sub2api_gateway_requests_total"][0].labels["failure_reason"])
}

type openAIStreamSampleSink struct {
	sample monitoring.OpsSample
}

func (s *openAIStreamSampleSink) Submit(sample monitoring.OpsSample) bool {
	s.sample = sample
	return true
}

func TestOpenAIResponsesWSV2StreamObservations(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			const accountName = "ws-ops"
			reg := prometheus.NewRegistry()
			metrics, err := monitoring.NewOpsMetrics(reg)
			require.NoError(t, err)
			sink := &openAIStreamSampleSink{}
			coverage := monitoring.NewOpsCoverage(metrics.Coverage, nil)
			ctx := monitoring.WithOpsRecorderDependencies(context.Background(), monitoring.NewAccountLabels([]string{accountName}), coverage, sink)
			ctx, rec := monitoring.BeginGatewayRequest(ctx, "/v1/responses", metrics)
			body := fmt.Sprintf(`{"model":"gpt-5.5","input":"hello","stream":%t}`, stream)
			rec.MarkBodyRead(int64(len(body)), int64(len(body)), "complete")
			writer := httptest.NewRecorder()
			c, _ := gin.CreateTestContext(writer)
			c.Request = httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(body)).WithContext(ctx)
			c.Request.Header.Set("User-Agent", "unit-test-agent/1.0")

			preamble := `{"type":"response.created","response":{"id":"resp_fixed"}}`
			// A physical message can contain multiple JSON documents. Count the
			// original length, including the whitespace between documents.
			deltas := `{"type":"response.output_text.delta","delta":""}  {"type":"response.output_text.delta","delta":"hello"}`
			terminal := `{"type":"response.completed","response":` + responsesOpsJSON + `}`
			conn := &openAIWSCaptureConn{events: [][]byte{[]byte(preamble), []byte(deltas), []byte(terminal)}}
			cfg := newOpenAIWSV2TestConfig()
			cfg.Gateway.OpenAIWS.MaxConnsPerAccount = 1
			cfg.Gateway.OpenAIWS.MaxIdlePerAccount = 1
			pool := newOpenAIWSConnPool(cfg)
			t.Cleanup(pool.Close)
			pool.setClientDialerForTest(&openAIWSCaptureDialer{conn: conn})
			svc := &OpenAIGatewayService{cfg: cfg, cache: &stubGatewayCache{}, httpUpstream: &httpUpstreamRecorder{},
				openaiWSResolver: NewOpenAIWSProtocolResolver(cfg), openaiWSPool: pool, toolCorrector: NewCodexToolCorrector()}
			account := &Account{ID: 5882, Name: accountName, Platform: PlatformOpenAI, Type: AccountTypeAPIKey,
				Status: StatusActive, Schedulable: true, Concurrency: 1, Credentials: map[string]any{"api_key": "sk-test"},
				Extra: map[string]any{"responses_websockets_v2_enabled": true}}
			result, err := svc.Forward(ctx, c, account, []byte(body))
			require.NoError(t, err)
			require.True(t, result.OpenAIWSMode)
			require.Equal(t, 1.0, forwardOpsCounter(forwardOpsGather(t, reg), "sub2api_upstream_requests_total"))
			rec.AddBytes("resp_downstream", int64(writer.Body.Len()), "complete")
			rec.Finalize(monitoring.FinalizeInput{Status: writer.Code})

			all := forwardOpsGather(t, reg)
			phases := all["sub2api_request_phase_seconds"]
			require.Len(t, phases, 7)
			for _, m := range phases {
				require.Equal(t, "responses", m.labels["endpoint_class"])
				require.EqualValues(t, 1, m.count)
			}
			upstream := all["sub2api_upstream_ttft_seconds"]
			require.Len(t, upstream, 1)
			require.Equal(t, map[string]string{"account": accountName, "endpoint_class": "responses"}, upstream[0].labels)
			require.EqualValues(t, 1, upstream[0].count)
			content := all["sub2api_first_content_token_seconds"]
			if stream {
				require.Len(t, content, 1)
				require.Equal(t, "responses", content[0].labels["endpoint_class"])
				require.EqualValues(t, 1, content[0].count)
				require.LessOrEqual(t, upstream[0].sum, content[0].sum)
				require.LessOrEqual(t, content[0].sum, all["sub2api_gateway_request_duration_seconds"][0].sum)
			} else {
				require.Empty(t, content)
			}
			require.Equal(t, "success", *sink.sample.Result)
			require.Equal(t, "complete", *sink.sample.BytesUpReqTotalStatus)
			conn.mu.Lock()
			payloadBytes := len(payloadAsJSONBytes(conn.lastWrite))
			conn.mu.Unlock()
			require.EqualValues(t, payloadBytes+1, *sink.sample.BytesUpReqTotal)
			require.Equal(t, "complete", *sink.sample.BytesRespUpstreamStatus)
			require.EqualValues(t, len(preamble)+len(deltas)+len(terminal), *sink.sample.BytesRespUpstream)
			require.Equal(t, 1.0, testutil.ToFloat64(metrics.Coverage.WithLabelValues("bytes")))
		})
	}
}

func TestOpenAIResponsesSSEProtocolCompletion(t *testing.T) {
	const delta = "data: {\"type\":\"response.output_text.delta\",\"delta\":\"ok\"}\n\n"
	for _, tc := range []struct {
		name, terminal, wantStatus string
		abort                      bool
	}{
		{"done", "data: [DONE]\n\n", "complete", false},
		{"completed", "data: {\"type\":\"response.completed\",\"response\":" + responsesOpsJSON + "}\n\n", "complete", false},
		{"abort_then_done", "data: [DONE]\n\n", "partial", true},
		{"read_error", "", "partial", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			reg := prometheus.NewRegistry()
			metrics, err := monitoring.NewOpsMetrics(reg)
			require.NoError(t, err)
			sink := &openAIStreamSampleSink{}
			ctx := monitoring.WithOpsRecorderDependencies(context.Background(), nil, monitoring.NewOpsCoverage(metrics.Coverage, nil), sink)
			ctx, rec := monitoring.BeginGatewayRequest(ctx, "/v1/responses", metrics)
			body := `{"model":"gpt-4o","stream":true,"instructions":"test","input":"hello"}`
			rec.MarkBodyRead(int64(len(body)), int64(len(body)), "complete")
			writer := httptest.NewRecorder()
			var downstream http.ResponseWriter = writer
			if tc.abort {
				downstream = &compatOpsFailWriter{writer}
			}
			c, _ := gin.CreateTestContext(downstream)
			c.Request = httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(body)).WithContext(ctx)
			cfg := &config.Config{Gateway: config.GatewayConfig{MaxLineSize: defaultMaxLineSize}}
			// An additional transport read fails. Only a protocol exit can
			// achieve full coverage with this reader.
			upstream := &forwardOpsUpstream{responses: func(int) *http.Response {
				return &http.Response{StatusCode: 200, Header: http.Header{"Content-Type": {"text/event-stream"}},
					Body: &streamReadCloser{payload: []byte(delta + tc.terminal), err: io.ErrUnexpectedEOF}}
			}}
			svc := &OpenAIGatewayService{cfg: cfg, httpUpstream: upstream,
				rateLimitService: &RateLimitService{cfg: cfg, accountRepo: &forwardOpsAccountRepo{}}, deferredService: &DeferredService{}}
			account := bridgeOpsAccount("chat_responses")
			account.Extra["openai_passthrough"] = true
			_, err = svc.Forward(ctx, c, account, []byte(body))
			if tc.name == "read_error" {
				require.Error(t, err)
			} else if !tc.abort {
				require.NoError(t, err)
			}
			rec.AddBytes("resp_downstream", int64(writer.Body.Len()), "complete")
			rec.Finalize(monitoring.FinalizeInput{Status: writer.Code})
			require.Equal(t, tc.wantStatus, *sink.sample.BytesRespUpstreamStatus)
			require.Equal(t, tc.wantStatus == "complete", rec.ResponseCompleted())
			wantCoverage := 0.0
			if tc.wantStatus == "complete" {
				wantCoverage = 1
				all := forwardOpsGather(t, reg)
				token := all["sub2api_first_content_token_seconds"][0]
				require.LessOrEqual(t, all["sub2api_upstream_ttft_seconds"][0].sum, token.sum)
				require.LessOrEqual(t, token.sum, all["sub2api_gateway_request_duration_seconds"][0].sum)
			}
			require.Equal(t, wantCoverage, testutil.ToFloat64(metrics.Coverage.WithLabelValues("bytes")))
		})
	}
}

func TestOpenAIStreamContentEvents(t *testing.T) {
	for _, payload := range []string{
		": keepalive", "[DONE]", `{"type":"response.output_text.delta","delta":{}}`, `{"type":"response.created"}`, `{"type":"response.output_text.delta","delta":""}`,
		`{"choices":[],"usage":{"completion_tokens":1}}`, `{"choices":[{"delta":{"role":"assistant","content":""}}]}`,
		`{"type":"message_start"}`, `{"type":"content_block_start","content_block":{"type":"text","text":""}}`,
		`{"type":"response.completed","response":{"output":[]}}`,
	} {
		require.False(t, openAIStreamHasContent(payload, ""), payload)
	}
	for _, payload := range []string{
		`{"type":"response.output_text.delta","delta":" "}`, `{"type":"response.reasoning_text.delta","delta":"think"}`,
		`{"choices":[{"delta":{"tool_calls":[{"function":{"name":"test"}}]}}]}`,
		`{"type":"content_block_delta","delta":{"partial_json":"{"}}`,
		`{"type":"content_block_delta","delta":{"thinking":"think"}}`,
		`{"type":"image_generation.partial_image","b64_json":"abcd"}`,
	} {
		require.True(t, openAIStreamHasContent(payload, ""), payload)
	}
}

func decoratedResponsesJSON() string { return `{"created_at":1700000000,` + responsesOpsJSON[1:] }

type panicObservationBody struct{ io.ReadCloser }

func (panicObservationBody) OpsObservationDirection() string            { panic("observation failed") }
func (panicObservationBody) OpsResponseHandle() *monitoring.OpsResponse { return nil }

type panicObservationUpstream struct{ forwardOpsUpstream }

func (*panicObservationUpstream) Do(*http.Request, string, int64, int) (*http.Response, error) {
	return &http.Response{StatusCode: 200, Header: http.Header{}, Body: panicObservationBody{io.NopCloser(strings.NewReader(decoratedResponsesJSON()))}}, nil
}

func TestOpenAIResponsesOpsPanickingResponseHandle(t *testing.T) {
	metrics, err := monitoring.NewOpsMetrics(prometheus.NewRegistry())
	require.NoError(t, err)
	ctx, rec := monitoring.BeginGatewayRequest(context.Background(), "/v1/responses", metrics)
	w := httptest.NewRecorder()
	c, _ := gin.CreateTestContext(w)
	c.Request = httptest.NewRequest("POST", "/v1/responses", nil).WithContext(ctx)
	svc := OpenAIGatewayService{cfg: &config.Config{}, httpUpstream: &panicObservationUpstream{}}
	_, err = svc.Forward(ctx, c, bridgeOpsAccount("chat_responses"), []byte(`{"model":"gpt-4o","input":"hi"}`))
	require.NoError(t, err)
	require.JSONEq(t, decoratedResponsesJSON(), w.Body.String())
	rec.Finalize(monitoring.FinalizeInput{Status: w.Code})
}

func runCountedWSForward(t *testing.T, conn openAIWSClientConn) (monitoring.OpsSample, error) {
	t.Helper()
	sink := &openAIStreamSampleSink{}
	reg := prometheus.NewRegistry()
	metrics, err := monitoring.NewOpsMetrics(reg)
	require.NoError(t, err)
	ctx := monitoring.WithOpsRecorderDependencies(context.Background(), nil, nil, sink)
	ctx, rec := monitoring.BeginGatewayRequest(ctx, "/v1/responses", metrics)
	cfg := newOpenAIWSV2TestConfig()
	pool := newOpenAIWSConnPool(cfg)
	t.Cleanup(pool.Close)
	pool.setClientDialerForTest(&openAIWSSingleConnDialer{conn})
	svc := OpenAIGatewayService{cfg: cfg, openaiWSPool: pool, cache: &stubGatewayCache{}, toolCorrector: NewCodexToolCorrector()}
	c, _ := gin.CreateTestContext(httptest.NewRecorder())
	c.Request = httptest.NewRequest("POST", "/v1/responses", nil).WithContext(ctx)
	a := bridgeOpsAccount("chat_responses")
	_, err = svc.forwardOpenAIWSV2(ctx, c, a, map[string]any{"model": "gpt-4o", "input": "hello", "stream": true}, "", "", "test", OpenAIWSProtocolDecision{Transport: OpenAIUpstreamTransportResponsesWebsocketV2}, false, true, "gpt-4o", "gpt-4o", time.Now(), 1, "", nil)
	rec.Finalize(monitoring.FinalizeInput{Status: openAIWSTurnStatus(err, 0)})
	if sink.sample.FirstContentTokenMs != nil {
		hist := forwardOpsGather(t, reg)["sub2api_first_content_token_seconds"]
		require.Len(t, hist, 1)
		require.EqualValues(t, 1, hist[0].count)
		require.InDelta(t, float64(*sink.sample.FirstContentTokenMs), hist[0].sum*1000, 1)
	}
	return sink.sample, err
}

func TestOpenAIWSV2ToolOnlyFirstContent(t *testing.T) {
	const gap = 75 * time.Millisecond
	conn := &openAIWSCaptureConn{events: [][]byte{
		[]byte(`{"type":"response.created","response":{"id":"resp_1"}}`),
		[]byte(`{"type":"response.output_item.added","item":{"type":"function_call","name":"lookup"}}`),
		[]byte(`{"type":"response.completed","response":{"id":"resp_1","output":[]}}`),
	}, readDelays: []time.Duration{0, gap, gap}}
	sample, err := runCountedWSForward(t, conn)
	require.NoError(t, err)
	require.NotNil(t, sample.FirstContentTokenMs)
	require.GreaterOrEqual(t, *sample.FirstContentTokenMs, int(gap.Milliseconds())-1)
	require.GreaterOrEqual(t, *sample.TotalMs-*sample.FirstContentTokenMs, int(gap.Milliseconds())-1)
}

func TestOpenAIWSV2FailedWriteBytes(t *testing.T) {
	sample, err := runCountedWSForward(t, &openAIWSCaptureConn{closed: true})
	require.Error(t, err)
	require.Equal(t, "partial", *sample.BytesUpReqTotalStatus)
	require.Zero(t, *sample.BytesUpReqTotal)
}

func dialInMemoryOpsWebSocket(t *testing.T, serve func(*coderws.Conn, *http.Request)) *coderws.Conn {
	t.Helper()
	listener := bufconn.Listen(1 << 20)
	server := &httptest.Server{Listener: listener, Config: &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := coderws.Accept(w, r, nil)
		if err != nil {
			t.Errorf("accept websocket: %v", err)
			return
		}
		defer conn.CloseNow()
		serve(conn, r)
	})}}
	server.Start()
	t.Cleanup(server.Close)
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	conn, _, err := coderws.Dial(ctx, server.URL, &coderws.DialOptions{HTTPClient: &http.Client{Transport: &http.Transport{DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) { return listener.DialContext(ctx) }}}})
	require.NoError(t, err)
	t.Cleanup(func() { conn.CloseNow() })
	return conn
}

func TestOpenAIWSV2WireRequestBytes(t *testing.T) {
	wire := make(chan []byte, 1)
	conn := dialInMemoryOpsWebSocket(t, func(conn *coderws.Conn, r *http.Request) {
		_, payload, err := conn.Read(r.Context())
		if err != nil {
			return
		}
		wire <- payload
		_ = conn.Write(r.Context(), coderws.MessageText, []byte(`{"type":"response.completed","response":{"id":"resp_1","output":[]}}`))
	})
	sample, err := runCountedWSForward(t, &coderOpenAIWSClientConn{conn: conn})
	require.NoError(t, err)
	payload := <-wire
	require.Equal(t, byte('\n'), payload[len(payload)-1])
	require.EqualValues(t, len(payload), *sample.BytesUpReqTotal)
	require.Equal(t, "complete", *sample.BytesUpReqTotalStatus)
}

type wsTurnSampleChannel chan monitoring.OpsSample

func (s wsTurnSampleChannel) Submit(sample monitoring.OpsSample) bool { s <- sample; return true }

func TestOpenAIWSTurnDownstreamBytesCoverage(t *testing.T) {
	for _, tc := range []struct {
		name         string
		status       int
		err          error
		abort        bool
		wantStatus   int
		wantResult   string
		wantBytes    string
		wantCoverage float64
	}{
		{name: "forbidden", status: http.StatusForbidden, wantStatus: http.StatusForbidden, wantResult: "rejected", wantBytes: "complete", wantCoverage: 1},
		{name: "admission busy", err: NewOpenAIWSTurnAdmissionError(http.StatusTooManyRequests, coderws.StatusTryAgainLater, "busy", nil), wantStatus: http.StatusTooManyRequests, wantResult: "rejected", wantBytes: "complete", wantCoverage: 1},
		{name: "client abort", status: http.StatusOK, abort: true, wantStatus: 499, wantResult: "client_abort", wantBytes: "partial", wantCoverage: 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			metrics, err := monitoring.NewOpsMetrics(prometheus.NewRegistry())
			require.NoError(t, err)
			coverage := monitoring.NewOpsCoverage(metrics.Coverage, nil)
			sink := &openAIStreamSampleSink{}
			ctx := monitoring.WithOpsRecorderDependencies(context.Background(), nil, coverage, sink)
			tracker := NewOpenAIWSTurnTracker(monitoring.WithOpsTurnFactory(ctx, metrics, "/v1/responses"))
			_, rec := tracker.EnsureTurn(nil, 1, "gpt-4o", 10)
			require.NotNil(t, rec)
			if tc.abort {
				rec.AddBytes("resp_downstream", 5, "partial")
				rec.MarkClientAbort("response")
			}
			tracker.FinalizeTurn(tc.err, tc.status)
			coverage.Flush()
			require.Equal(t, tc.wantStatus, *sink.sample.HTTPStatus)
			require.Equal(t, tc.wantResult, *sink.sample.Result)
			require.Equal(t, tc.wantBytes, *sink.sample.BytesRespDownstreamStatus)
			require.Equal(t, tc.wantCoverage, testutil.ToFloat64(metrics.Coverage.WithLabelValues("bytes")))
		})
	}
}

const wsOpsRecoverableError = `{"type":"error","status":400,"error":{"code":"invalid_event","message":"Invalid event"}}`

func TestOpenAIWSPassthroughTurnOpsBareErrorRecovery(t *testing.T) {
	for _, event := range []string{"response.completed", "response.done"} {
		t.Run(event, func(t *testing.T) {
			metrics, err := monitoring.NewOpsMetrics(prometheus.NewRegistry())
			require.NoError(t, err)
			sink := &openAIStreamSampleSink{}
			ctx := monitoring.WithOpsRecorderDependencies(context.Background(), nil, nil, sink)
			turn := &openAIWSPassthroughTurnOps{
				tracker: NewOpenAIWSTurnTracker(monitoring.WithOpsTurnFactory(ctx, metrics, "/v1/responses")),
				account: passthroughLifecycleAccount(),
			}
			turn.begin([]byte(`{"type":"response.create","model":"gpt-4o"}`), "gpt-4o")
			turn.attempt = turn.stream.rec.StartAttempt(turn.account.Name)
			turn.stream.handle = turn.stream.rec.BeginResponse(turn.attempt.Sent())
			turn.received([]byte(wsOpsRecoverableError))
			turn.delivered([]byte(wsOpsRecoverableError), nil)
			require.Equal(t, http.StatusBadRequest, turn.status)
			require.True(t, turn.deliveredError)

			completion := []byte(`{"type":"` + event + `","response":` + responsesOpsJSON + `}`)
			turn.received(completion)
			require.False(t, turn.deliveredError)
			turn.delivered(completion, nil)
			require.Equal(t, http.StatusOK, *sink.sample.HTTPStatus)
			require.Equal(t, "success", *sink.sample.Result)
			require.Nil(t, sink.sample.UpstreamErrorCode)
		})
	}
}

func TestOpenAIWSPassthroughMidTurnClientDisconnect(t *testing.T) {
	for _, tc := range []struct {
		name       string
		cause      error
		wantStatus int
		wantResult string
	}{
		{"client disconnect", context.Canceled, 499, "client_abort"},
		{"lease lost", ErrOpenAIWSIngressLeaseLost, http.StatusBadGateway, "upstream_error"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			reg := prometheus.NewRegistry()
			metrics, err := monitoring.NewOpsMetrics(reg)
			require.NoError(t, err)
			sink := &openAIStreamSampleSink{}
			ctx := monitoring.WithOpsRecorderDependencies(t.Context(), nil, nil, sink)
			tracker := NewOpenAIWSTurnTracker(monitoring.WithOpsTurnFactory(ctx, metrics, "/v1/responses"))
			clientCtx, cancelClient := context.WithCancelCause(ctx)
			defer cancelClient(nil)
			tracker.SetClientLifecycleContext(clientCtx)
			turn := &openAIWSPassthroughTurnOps{tracker: tracker, account: passthroughLifecycleAccount()}
			turn.begin([]byte(`{"type":"response.create","model":"gpt-4o"}`), "gpt-4o")
			turn.attempt = turn.stream.rec.StartAttempt(turn.account.Name)
			turn.stream.handle = turn.stream.rec.BeginResponse(turn.attempt.Sent())

			cancelClient(tc.cause)
			turn.finishResidual(nil)

			attempts := forwardOpsGather(t, reg)["sub2api_upstream_requests_total"]
			require.Len(t, attempts, 1)
			require.Equal(t, tc.wantResult, attempts[0].labels["result"])
			require.Equal(t, tc.wantStatus, *sink.sample.HTTPStatus)
			require.Equal(t, tc.wantResult, *sink.sample.Result)
		})
	}
}

func TestOpenAIWSCtxPoolClientDisconnect(t *testing.T) {
	first := []byte(`{"type":"response.create","model":"gpt-4o","input":"hi"}`)
	startProxy := func(t *testing.T, ctx context.Context, dialer openAIWSClientDialer, hooks *OpenAIWSIngressHooks) (*coderws.Conn, wsTurnSampleChannel, <-chan error) {
		t.Helper()
		metrics, err := monitoring.NewOpsMetrics(prometheus.NewRegistry())
		require.NoError(t, err)
		samples := make(wsTurnSampleChannel, 3)
		ctx = monitoring.WithOpsRecorderDependencies(ctx, nil, nil, samples)
		ctx = monitoring.WithOpsTurnFactory(ctx, metrics, "/v1/responses")
		cfg := passthroughLifecycleConfig()
		svc := newPassthroughLifecycleService(cfg, nil)
		svc.openaiWSPool = newOpenAIWSConnPool(cfg)
		svc.openaiWSPool.setClientDialerForTest(dialer)
		t.Cleanup(svc.openaiWSPool.Close)
		account := passthroughLifecycleAccount()
		account.Extra["openai_apikey_responses_websockets_v2_mode"] = OpenAIWSIngressModeCtxPool
		done := make(chan error, 1)
		conn := dialInMemoryOpsWebSocket(t, func(conn *coderws.Conn, r *http.Request) {
			c, _ := gin.CreateTestContext(httptest.NewRecorder())
			c.Request = r.WithContext(ctx)
			done <- svc.ProxyResponsesWebSocketFromClient(ctx, c, conn, account, "sk-test", first, hooks)
		})
		return conn, samples, done
	}

	t.Run("acquire turn lease", func(t *testing.T) {
		ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
		defer cancel()
		clientCtx, cancelClient := context.WithCancel(ctx)
		defer cancelClient()
		dialer := newOpenAIWSFirstDialBlockingCaptureDialer()
		_, samples, done := startProxy(t, clientCtx, dialer, &OpenAIWSIngressHooks{ClientLifecycleContext: clientCtx})
		select {
		case <-dialer.firstStarted:
			cancelClient()
		case <-ctx.Done():
			t.Fatal(ctx.Err())
		}
		err := <-done
		require.ErrorContains(t, err, "acquire upstream websocket")
		require.ErrorIs(t, err, context.Canceled)
		require.Len(t, samples, 1)
		turn := <-samples
		require.Equal(t, 499, *turn.HTTPStatus)
		require.Equal(t, "client_abort", *turn.Result)
	})

	t.Run("second turn slot wait", func(t *testing.T) {
		ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
		defer cancel()
		clientCtx, cancelClient := context.WithCancel(ctx)
		defer cancelClient()
		slotErr := NewOpenAIWSClientCloseError(coderws.StatusInternalError, "failed to acquire user concurrency slot", context.Canceled)
		hooks := &OpenAIWSIngressHooks{
			ClientLifecycleContext: clientCtx,
			BeforeTurn: func(turn int) error {
				if turn == 2 {
					cancelClient()
					return slotErr
				}
				return nil
			},
		}
		upstream := newStagedPassthroughConn()
		completion := `{"type":"response.completed","response":` + responsesOpsJSON + `}`
		upstream.Send(completion)
		conn, samples, done := startProxy(t, ctx, &openAIWSSingleConnDialer{upstream}, hooks)
		_, message, err := conn.Read(ctx)
		require.NoError(t, err)
		require.JSONEq(t, completion, string(message))
		require.NoError(t, conn.Write(ctx, coderws.MessageText, first))
		require.ErrorIs(t, <-done, slotErr)
		require.Len(t, samples, 2)
		firstTurn, secondTurn := <-samples, <-samples
		require.Equal(t, http.StatusOK, *firstTurn.HTTPStatus)
		require.Equal(t, "success", *firstTurn.Result)
		require.Equal(t, 499, *secondTurn.HTTPStatus)
		require.Equal(t, "client_abort", *secondTurn.Result)
	})
}

func TestOpenAIWSCtxPoolBareErrorRecovery(t *testing.T) {
	metrics, err := monitoring.NewOpsMetrics(prometheus.NewRegistry())
	require.NoError(t, err)
	sink := &openAIStreamSampleSink{}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	ctx = monitoring.WithOpsRecorderDependencies(ctx, nil, nil, sink)
	ctx = monitoring.WithOpsTurnFactory(ctx, metrics, "/v1/responses")
	account := passthroughLifecycleAccount()
	account.Extra["openai_apikey_responses_websockets_v2_mode"] = OpenAIWSIngressModeCtxPool
	upstream := newStagedPassthroughConn()
	cfg := passthroughLifecycleConfig()
	svc := newPassthroughLifecycleService(cfg, upstream)
	svc.openaiWSPool = newOpenAIWSConnPool(cfg)
	svc.openaiWSPool.setClientDialerForTest(&openAIWSSingleConnDialer{upstream})
	t.Cleanup(svc.openaiWSPool.Close)
	completion := `{"type":"response.completed","response":` + responsesOpsJSON + `}`
	upstream.Send(wsOpsRecoverableError)
	upstream.Send(completion)
	done := make(chan error, 1)
	conn := dialInMemoryOpsWebSocket(t, func(conn *coderws.Conn, r *http.Request) {
		c, _ := gin.CreateTestContext(httptest.NewRecorder())
		c.Request = r.WithContext(ctx)
		first := []byte(`{"type":"response.create","model":"gpt-4o","input":"hi"}`)
		done <- svc.ProxyResponsesWebSocketFromClient(ctx, c, conn, account, "sk-test", first, nil)
	})
	for _, want := range []string{wsOpsRecoverableError, completion} {
		_, message, err := conn.Read(ctx)
		require.NoError(t, err)
		require.JSONEq(t, want, string(message))
	}
	require.NoError(t, conn.Close(coderws.StatusNormalClosure, "done"))
	select {
	case err := <-done:
		require.NoError(t, err)
	case <-ctx.Done():
		t.Fatal(ctx.Err())
	}
	require.Equal(t, http.StatusOK, *sink.sample.HTTPStatus)
	require.Equal(t, "success", *sink.sample.Result)
	require.Nil(t, sink.sample.UpstreamErrorCode)
}

func TestOpenAIWSIngressTurnRecorderOwnership(t *testing.T) {
	for _, mode := range []string{OpenAIWSIngressModePassthrough, OpenAIWSIngressModeCtxPool, OpenAIWSIngressModeHTTPBridge} {
		t.Run(mode, func(t *testing.T) {
			upstream := newStagedPassthroughConn()
			account := passthroughLifecycleAccount()
			account.Extra["openai_apikey_responses_websockets_v2_mode"] = mode
			cfg := passthroughLifecycleConfig()
			svc := newPassthroughLifecycleService(cfg, upstream)
			pool := newOpenAIWSConnPool(cfg)
			pool.setClientDialerForTest(&openAIWSSingleConnDialer{upstream})
			t.Cleanup(pool.Close)
			svc.openaiWSPool = pool
			svc.httpUpstream = &forwardOpsUpstream{responses: func(int) *http.Response {
				return &http.Response{StatusCode: 200, Header: http.Header{"Content-Type": {"text/event-stream"}}, Body: io.NopCloser(strings.NewReader(responsesOpsSSE))}
			}}
			reg := prometheus.NewRegistry()
			metrics, err := monitoring.NewOpsMetrics(reg)
			require.NoError(t, err)
			coverage := monitoring.NewOpsCoverage(metrics.Coverage, nil)
			samples := make(wsTurnSampleChannel, 3)
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			session := monitoring.WithOpsRecorderDependencies(ctx, monitoring.NewAccountLabels([]string{account.Name}), coverage, samples)
			session = monitoring.WithOpsBaseMeta(session, monitoring.OpsRequestMeta{UserID: 1, APIKeyID: 2})
			session = monitoring.WithOpsTurnFactory(session, metrics, "/v1/responses")
			done := make(chan error, 1)
			conn := dialInMemoryOpsWebSocket(t, func(conn *coderws.Conn, r *http.Request) {
				_, first, err := conn.Read(ctx)
				if err != nil {
					done <- err
					return
				}
				c, _ := gin.CreateTestContext(httptest.NewRecorder())
				c.Request = r.WithContext(session)
				hooks := &OpenAIWSIngressHooks{
					BeforeRequest: func(turn int, _ []byte, _ string) error {
						if turn == 3 {
							return NewOpenAIWSClientCloseError(coderws.StatusPolicyViolation, "denied by local policy", nil)
						}
						return nil
					},
					BeforeTurn: func(turn int) error {
						if turn == 2 {
							time.Sleep(60 * time.Millisecond)
						}
						return nil
					},
					AfterTurn: func(_ int, result *OpenAIForwardResult, err error) {
						if result == nil || err != nil {
							return
						}
						rec := monitoring.RecorderFromContext(OpenAIWSTurnContext(session, c))
						body, latency := rec.UsageLogFields()
						if body == nil || latency == nil {
							t.Error("missing pre-submit usage observations")
						}
						time.Sleep(20 * time.Millisecond)
						rec.MarkFinish()
					},
				}
				err = svc.ProxyResponsesWebSocketFromClient(session, c, conn, account, "sk-test", first, hooks)
				if monitoring.RecorderFromContext(c.Request.Context()) != nil {
					t.Error("session retained a turn recorder")
				}
				done <- err
			})
			lastTTFT := 0.0
			var nextSentAt time.Time
			turnBody := func(turn int) []byte {
				return []byte(fmt.Sprintf(`{"type":"response.create","model":"gpt-4o","input":"turn %d"}`, turn))
			}
			for turn := 1; turn <= 2; turn++ {
				body := turnBody(turn)
				start := nextSentAt
				if start.IsZero() {
					if turn == 2 {
						time.Sleep(50 * time.Millisecond)
					}
					start = time.Now()
					require.NoError(t, conn.Write(ctx, coderws.MessageText, body))
				}
				if mode != OpenAIWSIngressModeHTTPBridge {
					if mode == OpenAIWSIngressModePassthrough {
						requirePassthroughUpstreamWrite(t, upstream, time.Second)
					}
					upstream.Send(`{"type":"response.output_text.delta","delta":"hi"}`)
					upstream.Send(`{"type":"response.completed","response":` + responsesOpsJSON + `}`)
				}
				for {
					_, msg, err := conn.Read(ctx)
					require.NoError(t, err)
					if strings.Contains(string(msg), `"response.completed"`) {
						break
					}
				}
				if mode == OpenAIWSIngressModePassthrough && turn == 1 {
					// A client may send its next create immediately on terminal delivery.
					nextSentAt = time.Now()
					require.NoError(t, conn.Write(ctx, coderws.MessageText, turnBody(2)))
				}
				select {
				case sample := <-samples:
					require.Equal(t, "success", *sample.Result)
					require.EqualValues(t, len(body), *sample.BytesInWire)
					require.NotNil(t, sample.FirstContentTokenMs)
					require.NotNil(t, sample.HeadersEndMs)
					require.GreaterOrEqual(t, *sample.FinishMs, 19)
					ttft := forwardOpsGather(t, reg)["sub2api_upstream_ttft_seconds"][0].sum
					if turn == 2 {
						require.GreaterOrEqual(t, *sample.GatewayMs+*sample.WaitMs, 59)
						require.Less(t, ttft-lastTTFT, float64(*sample.TotalMs-59)/1000)
					}
					lastTTFT = ttft
					require.LessOrEqual(t, *sample.TotalMs, int(time.Since(start).Milliseconds())+1)
				case <-ctx.Done():
					t.Fatal(ctx.Err())
				}
			}
			coverage.Flush()
			for _, kind := range []string{"account", "user", "bytes", "request", "body_bytes"} {
				require.Equal(t, 1.0, testutil.ToFloat64(metrics.Coverage.WithLabelValues(kind)), kind)
			}
			if mode == OpenAIWSIngressModePassthrough {
				require.NoError(t, conn.Write(ctx, coderws.MessageText, []byte(`{"type":"response.create","model":"gpt-4o","input":"denied"}`)))
				_, _, err := conn.Read(ctx)
				require.Error(t, err)
				select {
				case rejected := <-samples:
					require.Zero(t, *rejected.AttemptCount)
					require.Equal(t, 400, *rejected.HTTPStatus)
					require.Equal(t, "rejected", *rejected.Result)
				case <-ctx.Done():
					t.Fatal(ctx.Err())
				}
				require.Equal(t, 2.0, forwardOpsCounter(forwardOpsGather(t, reg), "sub2api_upstream_requests_total"))
			} else {
				require.NoError(t, conn.Close(coderws.StatusNormalClosure, "done"))
			}
			select {
			case err := <-done:
				if mode == OpenAIWSIngressModePassthrough {
					require.Error(t, err)
				} else {
					require.NoError(t, err)
				}
			case <-ctx.Done():
				t.Fatal(ctx.Err())
			}
			require.Empty(t, samples)

		})
	}
}

type unexpectedEOFWSConn struct{ openAIWSCaptureConn }

func (*unexpectedEOFWSConn) ReadMessage(context.Context) ([]byte, error) {
	return nil, io.ErrUnexpectedEOF
}

func observeWSForward(t *testing.T, prewarm bool, conns ...openAIWSClientConn) monitoring.OpsSample {
	t.Helper()
	reg := prometheus.NewRegistry()
	metrics, err := monitoring.NewOpsMetrics(reg)
	require.NoError(t, err)
	sink := &openAIStreamSampleSink{}
	coverage := monitoring.NewOpsCoverage(metrics.Coverage, nil)
	ctx := monitoring.WithOpsRecorderDependencies(context.Background(), nil, coverage, sink)
	ctx, rec := monitoring.BeginGatewayRequest(ctx, "/v1/responses", metrics)
	const body = `{"model":"gpt-4o","input":"hi","stream":true}`
	rec.MarkBodyRead(int64(len(body)), int64(len(body)), "complete")
	writer := httptest.NewRecorder()
	c, _ := gin.CreateTestContext(writer)
	c.Request = httptest.NewRequest("POST", "/v1/responses", strings.NewReader(body)).WithContext(ctx)
	cfg := newOpenAIWSV2TestConfig()
	cfg.Gateway.OpenAIWS.PrewarmGenerateEnabled = prewarm
	pool := newOpenAIWSConnPool(cfg)
	t.Cleanup(pool.Close)
	dialer := &openAIWSQueueDialer{conns: conns}
	pool.setClientDialerForTest(dialer)
	svc := OpenAIGatewayService{cfg: cfg, openaiWSPool: pool, openaiWSResolver: NewOpenAIWSProtocolResolver(cfg), cache: &stubGatewayCache{}, toolCorrector: NewCodexToolCorrector(), httpUpstream: &httpUpstreamRecorder{}}
	account := bridgeOpsAccount("chat_responses")
	account.Extra["responses_websockets_v2_enabled"] = true
	result, err := svc.Forward(ctx, c, account, []byte(body))
	require.NoError(t, err)
	require.True(t, result.OpenAIWSMode)
	require.Equal(t, len(conns), dialer.DialCount())
	require.True(t, rec.ResponseCompleted())
	require.False(t, rec.ResponseReadErr())
	rec.AddBytes("resp_downstream", int64(writer.Body.Len()), "complete")
	rec.Finalize(monitoring.FinalizeInput{Status: 200})
	require.Equal(t, "complete", *sink.sample.BytesRespUpstreamStatus)
	require.EqualValues(t, len(conns), *sink.sample.AttemptCount)
	require.Equal(t, 1.0, testutil.ToFloat64(metrics.Coverage.WithLabelValues("bytes")))
	return sink.sample
}

func TestOpenAIWSV2ReadErrorThenReplaySuccess(t *testing.T) {
	sample := observeWSForward(t, false, &unexpectedEOFWSConn{}, &openAIWSCaptureConn{events: [][]byte{
		[]byte(`{"type":"response.output_text.delta","delta":"ok"}`),
		[]byte(`{"type":"response.completed","response":` + responsesOpsJSON + `}`),
	}})
	require.Equal(t, "success", *sample.Result)
	require.Equal(t, 1, *sample.FailedAttempts)
}

func TestOpenAIWSV2PrewarmWireBytes(t *testing.T) {
	const prewarm = `{"type":"response.completed","response":{"id":"resp_warm","output":[]}}`
	const terminal = `{"type":"response.completed","response":` + responsesOpsJSON + `}`
	wire := make(chan []byte, 2)
	release := make(chan struct{})
	defer close(release)
	conn := dialInMemoryOpsWebSocket(t, func(conn *coderws.Conn, r *http.Request) {
		for _, event := range []string{prewarm, terminal} {
			_, message, err := conn.Read(r.Context())
			if err != nil {
				return
			}
			wire <- message
			if err := conn.Write(r.Context(), coderws.MessageText, []byte(event)); err != nil {
				return
			}
		}
		<-release
	})
	sample := observeWSForward(t, true, &coderOpenAIWSClientConn{conn: conn})
	first, second := <-wire, <-wire
	require.Contains(t, string(first), `"generate":false`)
	require.NotContains(t, string(second), `"generate":false`)
	require.EqualValues(t, len(first)+len(second), *sample.BytesUpReqTotal)
	require.EqualValues(t, len(prewarm)+len(terminal), *sample.BytesRespUpstream)
}

func TestOpenAIWSHTTPBridgeRetryRetainsTurn(t *testing.T) {
	reg := prometheus.NewRegistry()
	metrics, err := monitoring.NewOpsMetrics(reg)
	require.NoError(t, err)
	eligible := prometheus.NewCounter(prometheus.CounterOpts{Name: "ws_eligible"})
	samples := make(wsTurnSampleChannel, 2)
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	session := monitoring.WithOpsRecorderDependencies(ctx, nil, nil, samples)
	session = monitoring.WithOpsWSEligibleTurnCounter(session, eligible)
	session = monitoring.WithOpsTurnFactory(session, metrics, "/v1/responses")
	tracker := NewOpenAIWSTurnTracker(session)
	session = WithOpenAIWSTurnTracker(session, tracker)
	first := passthroughLifecycleAccount()
	first.Extra["openai_apikey_responses_websockets_v2_mode"] = OpenAIWSIngressModeHTTPBridge
	second := *first
	second.ID++
	second.Name = "second"
	svc := newPassthroughLifecycleService(passthroughLifecycleConfig(), nil)
	svc.httpUpstream = &forwardOpsUpstream{responses: func(call int) *http.Response {
		if call == 1 {
			return &http.Response{StatusCode: 502, Header: http.Header{}, Body: io.NopCloser(strings.NewReader(`{"error":{"message":"Bad gateway"}}`))}
		}
		return &http.Response{StatusCode: 200, Header: http.Header{"Content-Type": {"text/event-stream"}}, Body: io.NopCloser(strings.NewReader(responsesOpsSSE))}
	}}
	done := make(chan error, 1)
	conn := dialInMemoryOpsWebSocket(t, func(conn *coderws.Conn, r *http.Request) {
		_, body, err := conn.Read(ctx)
		if err != nil {
			done <- err
			return
		}
		c, _ := gin.CreateTestContext(httptest.NewRecorder())
		c.Request = r.WithContext(session)
		_, initial := tracker.EnsureTurn(c, 1, "gpt-4o", len(body))
		err = svc.ProxyResponsesWebSocketFromClient(session, c, conn, first, "sk-test", body, nil)
		if !tracker.IsRetryableFailover(err) {
			done <- fmt.Errorf("expected account failover, got %v", err)
			return
		}
		_, active := tracker.ActiveRecorder()
		if active != initial {
			done <- fmt.Errorf("turn recorder changed on failover")
			return
		}
		active.MarkSwitch()
		done <- svc.ProxyResponsesWebSocketFromClient(session, c, conn, &second, "sk-test", body, nil)
	})
	require.NoError(t, conn.Write(ctx, coderws.MessageText, []byte(`{"type":"response.create","model":"gpt-4o","input":"hi"}`)))
	for {
		_, msg, err := conn.Read(ctx)
		require.NoError(t, err)
		if strings.Contains(string(msg), "response.completed") {
			break
		}
	}
	require.NoError(t, conn.Close(coderws.StatusNormalClosure, "done"))
	select {
	case err := <-done:
		require.NoError(t, err)
	case <-ctx.Done():
		t.Fatal(ctx.Err())
	}
	require.Len(t, samples, 1)
	sample := <-samples
	require.Equal(t, "success", *sample.Result)
	require.Equal(t, 2, *sample.AttemptCount)
	require.Equal(t, second.ID, *sample.AccountID)
	require.Equal(t, 1.0, testutil.ToFloat64(eligible))
	all := forwardOpsGather(t, reg)
	require.Equal(t, 1.0, forwardOpsCounter(all, "sub2api_gateway_requests_total"))
	require.Equal(t, 1.0, forwardOpsCounter(all, "sub2api_account_switches_total"))
	attempts := all["sub2api_attempts_total"]
	require.Len(t, attempts, 1)
	require.Equal(t, "retried_success", attempts[0].labels["outcome"])
	require.Equal(t, 1.0, attempts[0].counter)
}

func TestOpenAIWSTurnEligibilityWithRecordingDisabled(t *testing.T) {
	eligible := prometheus.NewCounter(prometheus.CounterOpts{Name: "ws_eligible"})
	tracker := NewOpenAIWSTurnTracker(monitoring.WithOpsWSEligibleTurnCounter(context.Background(), eligible))
	require.Zero(t, testutil.ToFloat64(eligible))
	for turn := 1; turn <= 2; turn++ {
		for range 2 {
			_, rec := tracker.EnsureTurn(nil, turn, "gpt-4o", 10)
			require.Nil(t, rec)
		}
		tracker.FinalizeTurn(nil, 200)
		require.EqualValues(t, turn, testutil.ToFloat64(eligible))
	}
}

func TestOpenAIWSPassthroughFirstFramePolicyBlock(t *testing.T) {
	reg := prometheus.NewRegistry()
	metrics, err := monitoring.NewOpsMetrics(reg)
	require.NoError(t, err)
	sink := make(wsTurnSampleChannel, 2)
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	session := monitoring.WithOpsRecorderDependencies(ctx, nil, nil, sink)
	session, rec := monitoring.BeginGatewayRequest(session, "/v1/responses", metrics)
	svc := newPassthroughLifecycleService(passthroughLifecycleConfig(), nil)
	svc.settingService = newOpenAIGatewayServiceWithSettings(t, &OpenAIFastPolicySettings{Rules: []OpenAIFastPolicyRule{{
		ServiceTier: OpenAIFastTierPriority, Action: BetaPolicyActionBlock, Scope: BetaPolicyScopeAll,
	}}}).settingService
	done := make(chan error, 1)
	conn := dialInMemoryOpsWebSocket(t, func(conn *coderws.Conn, r *http.Request) {
		_, frame, err := conn.Read(ctx)
		if err != nil {
			done <- err
			return
		}
		c, _ := gin.CreateTestContext(httptest.NewRecorder())
		c.Request = r.WithContext(session)
		done <- svc.ProxyResponsesWebSocketFromClient(session, c, conn, passthroughLifecycleAccount(), "sk-test", frame, nil)
	})
	require.NoError(t, conn.Write(ctx, coderws.MessageText, []byte(`{"type":"response.create","model":"gpt-4o","input":"hi","service_tier":"priority"}`)))
	_, _, err = conn.Read(ctx)
	require.NoError(t, err)
	select {
	case err = <-done:
	case <-ctx.Done():
		t.Fatal(ctx.Err())
	}
	var blocked *OpenAIFastBlockedError
	require.ErrorAs(t, err, &blocked)
	require.Empty(t, sink, "the caller owns this recorder")
	rec.Finalize(monitoring.FinalizeInput{Status: openAIWSTurnStatus(err, 0)})
	sample := <-sink
	require.Equal(t, "rejected", *sample.Result)
	require.Equal(t, 403, *sample.HTTPStatus)
	require.Zero(t, *sample.AttemptCount)
	require.Zero(t, forwardOpsCounter(forwardOpsGather(t, reg), "sub2api_upstream_requests_total"))
}
