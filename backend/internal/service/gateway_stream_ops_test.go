//go:build unit

package service

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"testing/iotest"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/monitoring"
	"github.com/Wei-Shaw/sub2api/internal/pkg/apicompat"
	"github.com/gin-gonic/gin"
	"github.com/prometheus/client_golang/prometheus"
	dto "github.com/prometheus/client_model/go"
	"github.com/stretchr/testify/require"
)

type streamOpsFixture struct {
	c       *gin.Context
	resp    *http.Response
	rec     *monitoring.OpsRecorder
	attempt *monitoring.OpsAttempt
	reg     *prometheus.Registry
	metrics *monitoring.OpsMetrics
	sample  monitoring.OpsSample
}

func (f *streamOpsFixture) Submit(sample monitoring.OpsSample) bool {
	f.sample = sample
	return true
}

func newStreamOpsFixture(t *testing.T, ctx context.Context, body io.Reader) *streamOpsFixture {
	t.Helper()
	f := &streamOpsFixture{reg: prometheus.NewRegistry()}
	var err error
	f.metrics, err = monitoring.NewOpsMetrics(f.reg)
	require.NoError(t, err)
	coverage := monitoring.NewOpsCoverage(f.metrics.Coverage, nil)
	ctx = monitoring.WithOpsRecorderDependencies(ctx, nil, coverage, f)
	ctx, f.rec = monitoring.BeginGatewayRequest(ctx, "/v1/messages", f.metrics)
	f.c, _ = gin.CreateTestContext(httptest.NewRecorder())
	f.c.Request = httptest.NewRequest(http.MethodPost, "/v1/messages", nil).WithContext(ctx)
	f.rec.MarkBodyRead(2, 2, "complete")
	f.attempt = f.rec.StartAttempt("fixture")
	handle := f.attempt.Sent()
	f.rec.AddBytes("req_upstream", 2, "complete")
	f.attempt.NoteHeadersFor(handle, http.StatusOK)
	f.attempt.UseResponseFor(handle)
	f.resp = &http.Response{
		StatusCode: http.StatusOK,
		Header:     make(http.Header),
		Body:       monitoring.ObserveResponseBody(f.rec, f.attempt, handle, io.NopCloser(body)),
	}
	return f
}

func (f *streamOpsFixture) finish(t *testing.T) {
	t.Helper()
	require.NoError(t, f.resp.Body.Close())
	f.attempt.Done("success", "", monitoring.FailureEvidence{})
	f.rec.AddBytes("resp_downstream", int64(max(0, f.c.Writer.Size())), "complete")
	f.rec.MarkFinish()
	f.rec.Finalize(monitoring.FinalizeInput{Status: http.StatusOK})
}

func (f *streamOpsFixture) requireBytes(t *testing.T, status string, coverage float64) {
	t.Helper()
	require.NotNil(t, f.sample.BytesRespUpstreamStatus)
	require.Equal(t, status, *f.sample.BytesRespUpstreamStatus)
	var metric dto.Metric
	require.NoError(t, f.metrics.Coverage.WithLabelValues("bytes").Write(&metric))
	require.Equal(t, coverage, metric.GetGauge().GetValue())
}

func TestForwardOpsStreamingContent(t *testing.T) {
	gin.SetMode(gin.TestMode)
	gemini := &GeminiMessagesCompatService{}
	ag := newAntigravityCompatService(config.GatewayConfig{}, nil)
	gateway := newForwardPartialUsageServiceForTest(nil)
	const geminiUsage = "data: {\"usageMetadata\":{\"candidatesTokenCount\":3}}\n\n"
	const geminiTool = "data: {\"candidates\":[{\"content\":{\"parts\":[{\"functionCall\":{\"name\":\"lookup\",\"args\":{}}}]}}]}\n\n"
	const startEvent = `{"type":"message_start","message":{"type":"message","id":"m","role":"assistant","content":[],"usage":{"input_tokens":2}}}`
	const blockStop = `{"type":"content_block_stop","index":0}`
	const tool = `{"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"t","name":"lookup","input":{}}}`
	const usage = `{"type":"message_delta","usage":{"output_tokens":3}}`
	const stop = `{"type":"message_stop"}`
	for _, path := range []string{"anthropic", "anthropic_chat", "anthropic_responses", "gemini_messages", "gemini_chat", "gemini_native", "antigravity_gemini", "antigravity_claude", "antigravity_chat", "antigravity_upstream", "bedrock"} {
		for _, withContent := range []bool{false, true} {
			name := "control_only"
			if withContent {
				name = "tool_call"
			}
			t.Run(path+"/"+name, func(t *testing.T) {
				body := ": keepalive\n\n" + geminiUsage
				if withContent {
					body += geminiTool
				}
				body += "data: [DONE]\n\n"
				switch path {
				case "bedrock":
					body = string(bedrockChunkFrame(startEvent))
					if withContent {
						body += string(bedrockChunkFrame(tool)) + string(bedrockChunkFrame(blockStop))
					}
					body += string(bedrockChunkFrame(usage)) + string(bedrockChunkFrame(stop))
				case "anthropic", "anthropic_chat", "anthropic_responses", "antigravity_upstream":
					body = ": keepalive\n\nevent: ping\ndata: {\"type\":\"ping\"}\n\nevent: message_start\ndata: " + startEvent + "\n\n"
					if withContent {
						body += "event: content_block_start\ndata: " + tool + "\n\nevent: content_block_stop\ndata: " + blockStop + "\n\n"
					}
					body += "event: message_delta\ndata: " + usage + "\n\nevent: message_stop\ndata: " + stop + "\n\n"
				}
				f := newStreamOpsFixture(t, context.Background(), strings.NewReader(body))
				start := time.Now()
				var err error
				switch path {
				case "anthropic":
					_, err = gateway.handleStreamingResponse(f.c.Request.Context(), f.resp, f.c, &Account{}, start, "claude-test", "claude-test", false)
				case "anthropic_chat":
					_, err = gateway.handleCCStreamingFromAnthropic(f.resp, f.c, "claude-test", "claude-test", nil, start)
				case "anthropic_responses":
					_, err = gateway.handleResponsesStreamingResponse(f.resp, f.c, "claude-test", "claude-test", nil, start, apicompat.ResponsesClientToolMapping{})
				case "gemini_messages":
					_, err = gemini.handleStreamingResponse(f.c, f.resp, start, "gemini-test")
				case "gemini_chat":
					_, err = gemini.handleChatCompletionsStreamingResponseFromGemini(f.c, f.resp, start, "gemini-test", false, false)
				case "gemini_native":
					_, err = gemini.handleNativeStreamingResponse(f.c, f.resp, start, false, &Account{}, "", nil)
				case "antigravity_gemini":
					_, err = ag.handleGeminiStreamingResponse(f.c, f.resp, start)
				case "antigravity_claude":
					_, err = ag.handleClaudeStreamingResponse(f.c, f.resp, start, "gemini-test")
				case "antigravity_chat":
					_, err = ag.handleChatCompletionsStreamingFromAntigravity(f.c, f.resp, start, "gemini-test", false)
				case "antigravity_upstream":
					ag.streamUpstreamResponse(f.c, f.resp, start)
				case "bedrock":
					_, err = gateway.handleBedrockStreamingResponse(f.c.Request.Context(), f.resp, f.c, &Account{}, start, "claude-test")
				}
				if path == "antigravity_chat" && !withContent {
					var failover *UpstreamFailoverError
					require.ErrorAs(t, err, &failover)
				} else {
					require.NoError(t, err)
				}
				f.finish(t)
				all := forwardOpsGather(t, f.reg)
				if withContent {
					requireForwardContentTiming(t, all, "responses")
				} else {
					require.Empty(t, all["sub2api_first_content_token_seconds"])
				}
			})
		}
	}
}

func TestForwardOpsBufferedGeminiTerminatorBeforeEOF(t *testing.T) {
	const payload = "data: {\"candidates\":[{\"content\":{\"parts\":[{\"text\":\"ok\"}]}}]}\n\ndata: [DONE]\n"
	for _, scenario := range []string{"complete", "unobserved_transport", "client_cancel", "read_error_with_terminator"} {
		t.Run(scenario, func(t *testing.T) {
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			// A second transport read would fail. The collector returns at [DONE].
			var reader io.Reader = io.MultiReader(strings.NewReader(payload), iotest.ErrReader(io.ErrUnexpectedEOF))
			if scenario == "read_error_with_terminator" {
				reader = iotest.DataErrReader(reader)
			}
			f := newStreamOpsFixture(t, ctx, reader)
			complete := scenario == "complete" || scenario == "unobserved_transport"
			if scenario == "unobserved_transport" {
				f.resp.Body = io.NopCloser(reader)
			}
			if scenario == "client_cancel" {
				cancel()
				f.rec.MarkClientAbort("response")
			}
			_, _, err := collectGeminiSSE(f.c, nil, f.resp.Body, false)
			require.NoError(t, err)
			require.Equal(t, complete, f.rec.ResponseCompleted())
			f.finish(t)
			require.NotNil(t, f.sample.BytesRespUpstream)
			require.EqualValues(t, len(payload), *f.sample.BytesRespUpstream)
			if complete {
				f.requireBytes(t, "complete", 1)
			} else {
				f.requireBytes(t, "partial", 0)
			}
			require.Empty(t, forwardOpsGather(t, f.reg)["sub2api_first_content_token_seconds"])
		})
	}
}

func TestForwardOpsAnthropicTerminatorBeforeEOF(t *testing.T) {
	for _, terminal := range []string{"data: [DONE]\n\n", "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"} {
		t.Run(strings.Split(terminal, "\n")[0], func(t *testing.T) {
			tail, release := io.Pipe()
			defer release.Close()
			reader := io.MultiReader(strings.NewReader(": keepalive\n\nevent: ping\ndata: {\"type\":\"ping\"}\n\n"+terminal), tail)
			f := newStreamOpsFixture(t, context.Background(), reader)
			done := make(chan error, 1)
			go func() {
				_, err := (&GatewayService{}).handleStreamingResponseAnthropicAPIKeyPassthrough(f.c.Request.Context(), f.resp, f.c, &Account{}, time.Now(), "claude-test")
				done <- err
			}()
			require.Eventually(t, f.rec.ResponseCompleted, 3*time.Second, time.Millisecond)
			// Close the observed body while the scanner is still waiting for EOF.
			require.NoError(t, f.resp.Body.Close())
			require.NoError(t, release.Close())
			select {
			case err := <-done:
				require.NoError(t, err)
			case <-time.After(3 * time.Second):
				t.Fatal("passthrough did not finish after EOF")
			}
			f.finish(t)
			f.requireBytes(t, "complete", 1)
			require.Empty(t, forwardOpsGather(t, f.reg)["sub2api_first_content_token_seconds"])
		})
	}
}

func TestForwardOpsPassthroughDisconnectDrainsToEOF(t *testing.T) {
	const payload = "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"
	f := newStreamOpsFixture(t, context.Background(), strings.NewReader(payload))
	f.c.Writer = &failWriteResponseWriter{f.c.Writer}
	result, err := (&GatewayService{}).handleStreamingResponseAnthropicAPIKeyPassthrough(f.c.Request.Context(), f.resp, f.c, &Account{}, time.Now(), "claude-test")
	require.NoError(t, err)
	require.True(t, result.clientDisconnect)
	require.False(t, f.rec.ResponseCompleted())
	f.finish(t)
	f.requireBytes(t, "partial", 0)
}

func TestForwardOpsBedrockTruncatedFrame(t *testing.T) {
	frame := bedrockChunkFrame(`{"type":"message_stop"}`)
	f := newStreamOpsFixture(t, context.Background(), strings.NewReader(string(frame[:12])))
	// The legacy decoder returns EOF when the body ends immediately after its
	// prelude. Preserve the forwarder's result while recording the truncated frame.
	_, err := (&GatewayService{}).handleBedrockStreamingResponse(f.c.Request.Context(), f.resp, f.c, &Account{}, time.Now(), "claude-test")
	require.NoError(t, err)
	require.False(t, f.rec.ResponseCompleted())
	f.finish(t)
	f.requireBytes(t, "partial", 0)
}

func TestForwardOpsBufferedReadErrorWithoutUsageSubmission(t *testing.T) {
	// The transport can deliver a complete content frame and its final error in
	// one Read. The parser sees the frame after BodyDoneFor has timestamped it.
	const frame = "data: {\"candidates\":[{\"content\":{\"parts\":[{\"text\":\"ok\"}]}}]}\n\n"
	reader := iotest.DataErrReader(io.MultiReader(strings.NewReader(frame), iotest.ErrReader(io.ErrUnexpectedEOF)))
	f := newStreamOpsFixture(t, context.Background(), reader)
	_, err := (&GeminiMessagesCompatService{}).handleStreamingResponse(f.c, f.resp, time.Now(), "gemini-test")
	require.Error(t, err)
	require.NoError(t, f.resp.Body.Close())
	f.attempt.Done("upstream_error", "unknown", monitoring.FailureEvidence{})
	// The error path returns without submitting usage, so there is no MarkFinish.
	f.rec.Finalize(monitoring.FinalizeInput{Status: http.StatusBadGateway})
	requireForwardContentTiming(t, forwardOpsGather(t, f.reg), "responses")
}

func TestForwardOpsAntigravityBufferedContent(t *testing.T) {
	const frame = "data: {\"candidates\":[{\"content\":{\"parts\":[{\"text\":\"ok\"}]}}]}\n\n"
	f := newStreamOpsFixture(t, context.Background(), strings.NewReader(frame))
	ag := newAntigravityCompatService(config.GatewayConfig{}, nil)
	result, err := ag.handleGeminiStreamToNonStreaming(f.c, f.resp, time.Now())
	require.NoError(t, err)
	require.NotNil(t, result.firstTokenMs, "preserve the existing upstream timing")
	f.finish(t)
	require.Nil(t, f.sample.FirstContentTokenMs)
	require.Empty(t, forwardOpsGather(t, f.reg)["sub2api_first_content_token_seconds"])
}
