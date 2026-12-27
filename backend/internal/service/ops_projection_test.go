package service

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"math"
	"strings"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/monitoring"
	"github.com/stretchr/testify/require"
)

func projectionSample(t *testing.T) monitoring.OpsSample {
	t.Helper()
	t.Setenv("SUB2API_OPS_PROJECTION_TOKEN", rand.Text())
	t.Setenv("SUB2API_OPS_PROJECTION_SALT", rand.Text())
	return monitoring.OpsSample{
		ObservedAt: time.Now().Add(-time.Second), RequestID: "req", ClientRequestID: new("corr"),
		EndpointClass: new("responses"), Node: new("test-pod"), HTTPStatus: new(200), APIKeyID: new(int64(17)),
		AccountID: new(int64(91919191)), AttemptCount: new(2), Result: new("success"),
		BodyReadMs: new(1), WaitMs: new(2), GatewayMs: new(3), UpstreamMs: new(4), ResponseMs: new(5), FinishMs: new(6),
		HeadersEndMs: new(91), FirstContentTokenMs: new(92), BytesInWire: new(int64(100)), BytesRespDownstream: new(int64(200)),
		Projection: &monitoring.OpsProjectionMeta{Node: "test-node", Protocol: "http", Terminal: "unknown",
			InitialAccountID: 81818181, AccountSwitches: 1, CooldownTriggered: true, StreamEOFSeen: new(false)},
	}
}

func TestOpsProjectionExactWindowAndSource(t *testing.T) {
	s := projectionSample(t)
	store := &sampleRingStoreStub{}
	w := newOpsSampleWriterWithStore(store, 1000, 1)
	add := func(s monitoring.OpsSample) {
		b, err := json.Marshal(w.ringSample(s))
		require.NoError(t, err)
		store.items = append(store.items, string(b))
	}
	query := func(kind, value string, minutes int) *OpsProjectionResponse {
		out, err := w.RequestProjection(t.Context(), kind, value, minutes)
		require.NoError(t, err)
		return out
	}
	add(s)
	old := s
	old.ObservedAt = time.Now().Add(-2 * time.Minute)
	add(old)
	future := s
	future.ObservedAt = time.Now().Add(time.Hour)
	add(future)
	for _, tc := range [][2]string{{"request_id", "corr"}, {"client_request_id", "req"}, {"request_id", "REQ"}, {"request_id", "re"}} {
		out := query(tc[0], tc[1], 1)
		require.Equal(t, "not_found", out.MatchStatus)
		require.Nil(t, out.Projection)
		require.Empty(t, out.Candidates)
	}
	require.Equal(t, "unique_match", query("client_request_id", "corr", 1).MatchStatus)
	out := query("request_id", "req", 3)
	require.Equal(t, "ambiguous_candidates", out.MatchStatus)
	require.Nil(t, out.Projection)
	require.Len(t, out.Candidates, 2)
	require.Equal(t, "K17", *out.Candidates[0].KeyRef)
	filler := s
	filler.RequestID = "other"
	for range 501 {
		add(filler)
	}
	add(s)
	require.Equal(t, "ambiguous_candidates", query("request_id", "req", 1).MatchStatus)
	w.maxItems = len(store.items)
	require.Equal(t, "ring_evicted", query("request_id", "absent", 3).SampleSourceStatus)
	require.Equal(t, "ok", query("request_id", "absent", 1).SampleSourceStatus)
	store.items = []string{"invalid"}
	require.Equal(t, "partial", query("request_id", "absent", 3).SampleSourceStatus)
	store.listErr = errors.New("private")
	_, err := w.RequestProjection(t.Context(), "request_id", "req", 3)
	require.ErrorIs(t, err, errProjectionUnavailable)
	w = nil
	require.Equal(t, "disabled", query("request_id", "req", 3).SampleSourceStatus)
}

func TestOpsProjectionCandidatesBounded(t *testing.T) {
	s := projectionSample(t)
	s.Node = new(strings.Repeat("x", 63))
	s.APIKeyID = new(int64(math.MaxInt64))
	s.AccountName = new("private")
	store := &sampleRingStoreStub{}
	w := newOpsSampleWriterWithStore(store, 1000, 1)
	b, err := json.Marshal(w.ringSample(s))
	require.NoError(t, err)
	for range 100 {
		store.items = append(store.items, string(b))
	}
	out, err := w.RequestProjection(t.Context(), "request_id", "req", 1)
	require.NoError(t, err)
	require.Equal(t, "ambiguous_candidates", out.MatchStatus)
	require.Equal(t, "partial", out.SampleSourceStatus)
	require.Nil(t, out.Projection)
	require.Len(t, out.Candidates, maxProjectionCandidates)
	data, err := json.Marshal(out)
	require.NoError(t, err)
	require.LessOrEqual(t, len(data), 16*1024)
	require.NotContains(t, string(data), "private")
	var cand map[string]any
	raw, err := json.Marshal(out.Candidates[0])
	require.NoError(t, err)
	require.NoError(t, json.Unmarshal(raw, &cand))
	require.Len(t, cand, 4)
	for _, k := range []string{"time", "pod", "key_ref", "http_status"} {
		require.Contains(t, cand, k)
	}
}

func TestOpsProjectionPrivacyAndPhases(t *testing.T) {
	s := projectionSample(t)
	s.AccountName = new("fixture-account")
	s.UserEmail = new("fixture@example.invalid")
	s.APIKeyName = new("fixture-key")
	s.APIKeyMasked = new("fixture-mask")
	s.Endpoint = new("https://fixture.invalid/path")
	s.ErrorMessage = new("fixture-error 192.0.2.1 fixture-dialogue fixture-cache fixture-turn")
	s.FailureReason = new("fixture-freeform")
	s.UpstreamErrorCode = new("fixture-code")
	s.Model = new("fixture-body")
	store := &sampleRingStoreStub{}
	w := newOpsSampleWriterWithStore(store, 100, 1)
	w.Start()
	accepted := w.Submit(s)
	w.Stop()
	require.True(t, accepted)
	require.Len(t, store.items, 1)
	require.NotContains(t, store.items[0], "81818181")
	out, err := w.RequestProjection(t.Context(), "request_id", "req", 1)
	require.NoError(t, err)
	require.Equal(t, "ok", out.SampleSourceStatus)
	require.Equal(t, "unique_match", out.MatchStatus)
	require.Empty(t, out.Candidates)
	p := out.Projection
	require.NotNil(t, p)
	require.Nil(t, p.FailureReasonCode)
	require.Nil(t, p.EdgeTerminationCode)
	require.Equal(t, "unknown", p.StreamTerminalStatus)
	for _, slot := range []*string{p.AccountPool.InitialSlot, p.AccountPool.FinalSlot} {
		require.NotNil(t, slot)
		require.Regexp(t, `^Acct#[0-9a-f]{8}$`, *slot)
	}
	require.Equal(t, *accountSlot(w.projectionSalt, 81818181), *p.AccountPool.InitialSlot)
	require.Equal(t, *accountSlot(w.projectionSalt, 91919191), *p.AccountPool.FinalSlot)
	require.NotEqual(t, *p.AccountPool.InitialSlot, *p.AccountPool.FinalSlot)
	data, err := json.Marshal(out)
	require.NoError(t, err)
	for _, bad := range []string{"fixture", "192.0.2.1", "example.invalid", "81818181", "91919191", "account_id", "error_message", "request_id", "api_key", "client_ip", "upstream_url", "turn_state"} {
		require.NotContains(t, string(data), bad)
	}
	var root map[string]any
	require.NoError(t, json.Unmarshal(data, &root))
	require.Len(t, root, 6)
	fields := root["projection"].(map[string]any)
	require.Len(t, fields, 18)
	require.NotContains(t, fields, "failure_stage")
	require.Nil(t, fields["prompt_cache"])
	require.Equal(t, 91.0, fields["timing_ms"].(map[string]any)["headers_end_ms"])
	require.Equal(t, map[string]any{"body_read": 1.0, "wait": 2.0, "gateway": 3.0, "upstream": 4.0, "response": 5.0, "finish": 6.0}, fields["phases_ms"])
	require.Equal(t, map[string]any{"upstream_first_byte": 91.0, "first_content_token": 92.0}, fields["ttft_ms"])
	require.Equal(t, map[string]any{"request_bytes": 100.0, "response_bytes": 200.0, "stream_eof_seen": false}, fields["bytes"])
	require.Equal(t, 2, p.AccountPool.Attempts)
	require.Equal(t, 1, p.AccountPool.AccountSwitches)
	require.True(t, p.AccountPool.CooldownTriggered)
	for _, salt := range []string{"", "too-short"} {
		w.projectionSalt = salt
		out, err = w.RequestProjection(context.Background(), "request_id", "req", 1)
		require.NoError(t, err)
		require.Nil(t, out.Projection.AccountPool.InitialSlot)
		require.Nil(t, out.Projection.AccountPool.FinalSlot)
	}
}

func TestOpsProjectionAllowlist(t *testing.T) {
	s := projectionSample(t)
	w := newOpsSampleWriterWithStore(nil, 100, 1)
	s.Result = nil // Legacy samples without a result retain their allowlisted terminal value.
	for _, terminal := range []string{"completed", "client_abort_during_response", "stream_error", "upstream_read_timeout", "unknown"} {
		s.Projection.Terminal = terminal
		row := w.ringSample(s)
		require.Equal(t, terminal, row.project(row.candidate(), "").StreamTerminalStatus)
	}
	s.Projection.Terminal = "private"
	s.Node = new("user@example.invalid")
	s.Projection.Node = "192.0.2.1"
	s.WaitMs = nil
	s.BodyReadMs = new(-1)
	s.BytesInWire = new(int64(-1))
	row := w.ringSample(s)
	p := row.project(row.candidate(), "")
	require.Equal(t, "unknown", p.StreamTerminalStatus)
	require.Equal(t, "unknown", p.Pod)
	require.Equal(t, "unknown", p.Node)
	require.Nil(t, p.Phases.BodyRead)
	require.Nil(t, p.Phases.Wait)
	require.Nil(t, p.Bytes.RequestBytes)
	row.FailureReason = new("upstream_rate_limit")
	row.UpstreamStatus = new(429)
	require.Equal(t, "upstream_429", *row.project(row.candidate(), "").FailureReasonCode)
	row.FailureReason = new("upstream_server_error")
	require.Equal(t, "upstream_5xx", *row.project(row.candidate(), "").FailureReasonCode)
	row.Meta.BodyMissing, row.Meta.SendMissing, row.Meta.HeadersMissing, row.Meta.FinishMissing = true, true, true, true
	p = row.project(row.candidate(), "")
	require.Nil(t, p.Phases.Response)
	require.Nil(t, p.Phases.Upstream)
	require.Nil(t, p.Phases.Finish)
	row.EndpointClass = new("images")
	require.Nil(t, row.project(row.candidate(), ""))
}
