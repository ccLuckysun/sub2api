package monitoring

import (
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/testutil"
	dto "github.com/prometheus/client_model/go"
	"github.com/prometheus/common/expfmt"
	"github.com/stretchr/testify/require"
)

func exerciseOpsMetrics(m *OpsMetrics) {
	m.OpsRecordedRequests.WithLabelValues("http").Inc()
	m.RequestPhase.WithLabelValues("body_read", "responses").Observe(.02)
	m.TransferBytes.WithLabelValues("in_wire").Add(42)
	m.RequestBody.WithLabelValues("responses").Observe(42)
	m.UpstreamRequests.WithLabelValues("unknown", "success", "").Inc()
	m.ModelRequests.WithLabelValues("gpt", "success").Inc()
	m.Attempts.WithLabelValues("first_success").Inc()
	m.AccountSwitches.Inc()
	m.ClientAbort.WithLabelValues("body_read").Inc()
	m.GatewayRequests.WithLabelValues("success", "").Inc()
	m.UpstreamTTFT.WithLabelValues("unknown", "responses").Observe(.02)
	m.FirstContentToken.WithLabelValues("responses").Observe(.1)
	m.RequestPhaseMax.WithLabelValues("body_read", "responses").Set(.02)
	m.RequestBodyMax.WithLabelValues("responses").Set(42)
	m.FirstContentTokenMax.WithLabelValues("responses").Set(.1)
	m.GatewayRequestDuration.WithLabelValues("responses").Observe(.15)
	m.WSActiveConnections.WithLabelValues("responses").Set(1)
	m.WSConnectionsTotal.WithLabelValues("responses", "connected").Inc()
	m.RecordPromptCache("/v1/chat/completions", "gpt-5", 100_000, 0, 0, true)
	m.CodexTurnStateEvents.WithLabelValues("responses", "captured").Inc()
	m.RecordAppState(AppStateSnapshot{
		DBActiveConnections:         4,
		DBIdleConnections:           8,
		RedisUp:                     true,
		AccountsActive:              12,
		AccountsConcurrencyCapacity: 120,
		ConcurrencyQueueDepth:       3,
	})
}

func TestOpsMetricContract(t *testing.T) {
	reg := prometheus.NewPedanticRegistry()
	m, err := NewOpsMetrics(reg)
	require.NoError(t, err)
	exerciseOpsMetrics(m)
	families, err := reg.Gather()
	require.NoError(t, err)
	require.Len(t, families, 27)
	duration := []float64{.005, .01, .025, .05, .1, .25, .5, 1, 2.5, 5, 10, 30, 60}
	reqDuration := RequestDurationBuckets()
	body := []float64{1024, 4096, 16384, 65536, 262144, 1048576, 4194304, 16777216, 67108864, 268435456}
	specs := map[string]struct {
		kind    dto.MetricType
		labels  []string
		buckets []float64
	}{
		"sub2api_request_phase_seconds":             {dto.MetricType_HISTOGRAM, []string{"endpoint_class", "phase"}, duration},
		"sub2api_ops_recorded_requests_total":       {dto.MetricType_COUNTER, []string{"transport"}, nil},
		"sub2api_transfer_bytes_total":              {dto.MetricType_COUNTER, []string{"direction"}, nil},
		"sub2api_request_body_bytes":                {dto.MetricType_HISTOGRAM, []string{"endpoint_class"}, body},
		"sub2api_upstream_requests_total":           {dto.MetricType_COUNTER, []string{"account", "failure_reason", "result"}, nil},
		"sub2api_model_requests_total":              {dto.MetricType_COUNTER, []string{"model_class", "result"}, nil},
		"sub2api_attempts_total":                    {dto.MetricType_COUNTER, []string{"outcome"}, nil},
		"sub2api_account_switches_total":            {dto.MetricType_COUNTER, nil, nil},
		"sub2api_client_abort_total":                {dto.MetricType_COUNTER, []string{"stage"}, nil},
		"sub2api_metric_coverage_ratio":             {dto.MetricType_GAUGE, []string{"kind"}, nil},
		"sub2api_gateway_requests_total":            {dto.MetricType_COUNTER, []string{"failure_reason", "result"}, nil},
		"sub2api_upstream_ttft_seconds":             {dto.MetricType_HISTOGRAM, []string{"account", "endpoint_class"}, duration},
		"sub2api_gateway_request_duration_seconds":  {dto.MetricType_HISTOGRAM, []string{"endpoint_class"}, reqDuration},
		"sub2api_first_content_token_seconds":       {dto.MetricType_HISTOGRAM, []string{"endpoint_class"}, nil},
		"sub2api_request_phase_max_seconds":         {dto.MetricType_GAUGE, []string{"endpoint_class", "phase"}, nil},
		"sub2api_request_body_max_bytes":            {dto.MetricType_GAUGE, []string{"endpoint_class"}, nil},
		"sub2api_first_content_token_max_seconds":   {dto.MetricType_GAUGE, []string{"endpoint_class"}, nil},
		"sub2api_app_db_connections":                {dto.MetricType_GAUGE, []string{"state"}, nil},
		"sub2api_app_redis_up":                      {dto.MetricType_GAUGE, nil, nil},
		"sub2api_app_accounts_active":               {dto.MetricType_GAUGE, nil, nil},
		"sub2api_app_accounts_concurrency_capacity": {dto.MetricType_GAUGE, nil, nil},
		"sub2api_app_concurrency_queue_depth":       {dto.MetricType_GAUGE, nil, nil},
		"sub2api_ws_active_connections":             {dto.MetricType_GAUGE, []string{"endpoint"}, nil},
		"sub2api_ws_connections_total":              {dto.MetricType_COUNTER, []string{"endpoint", "outcome"}, nil},
		"sub2api_prompt_cache_tokens_total":         {dto.MetricType_COUNTER, []string{"endpoint_class", "kind", "model_class"}, nil},
		"sub2api_hot_cache_miss_total":              {dto.MetricType_COUNTER, []string{"endpoint_class", "model_class", "severity"}, nil},
		"sub2api_codex_turn_state_events_total":     {dto.MetricType_COUNTER, []string{"action", "endpoint_class"}, nil},
	}
	for _, family := range families {
		spec, ok := specs[family.GetName()]
		require.True(t, ok, family.GetName())
		require.NotEmpty(t, family.GetHelp(), family.GetName())
		require.Equal(t, spec.kind, family.GetType())
		for _, metric := range family.Metric {
			var labels []string
			for _, label := range metric.Label {
				labels = append(labels, label.GetName())
			}
			require.Equal(t, spec.labels, labels, family.GetName())
			if spec.kind == dto.MetricType_HISTOGRAM {
				require.NotNil(t, metric.Histogram.Schema)
				require.NotEmpty(t, metric.Histogram.PositiveSpan)
				var boundaries []float64
				for _, bucket := range metric.Histogram.Bucket {
					boundaries = append(boundaries, bucket.GetUpperBound())
				}
				require.Equal(t, spec.buckets, boundaries, family.GetName())
				require.EqualValues(t, 1, metric.Histogram.GetSampleCount())
			}
		}
		t.Logf("%s: %s labels=%v finite_buckets=%v PASS", family.GetName(), spec.kind, spec.labels, spec.buckets)
	}
	require.Equal(t, 4.0, testutil.ToFloat64(m.AppDBConnections.WithLabelValues("active")))
	require.Equal(t, 8.0, testutil.ToFloat64(m.AppDBConnections.WithLabelValues("idle")))
	require.Equal(t, 1.0, testutil.ToFloat64(m.AppRedisUp))
	require.Equal(t, 12.0, testutil.ToFloat64(m.AppAccountsActive))
	require.Equal(t, 120.0, testutil.ToFloat64(m.AppAccountsConcurrencyCap))
	require.Equal(t, 3.0, testutil.ToFloat64(m.AppConcurrencyQueueDepth))

	m.RecordAppState(AppStateSnapshot{RedisUp: false})
	require.Equal(t, 0.0, testutil.ToFloat64(m.AppRedisUp))

	// Bucket helpers cannot mutate future histogram definitions.
	OpsDurationBuckets()[0] = 999
	OpsBodyBuckets()[0] = 999
	require.Equal(t, duration, OpsDurationBuckets())
	require.Equal(t, body, OpsBodyBuckets())
}

func TestOpsRegistrationIsolationAndErrors(t *testing.T) {
	// Observe a private registration while the process default registry is empty.
	oldReg, oldGather := prometheus.DefaultRegisterer, prometheus.DefaultGatherer
	empty := prometheus.NewRegistry()
	prometheus.DefaultRegisterer, prometheus.DefaultGatherer = empty, empty
	defer func() { prometheus.DefaultRegisterer, prometheus.DefaultGatherer = oldReg, oldGather }()
	reg := prometheus.NewRegistry()
	m, err := NewOpsMetrics(reg)
	require.NoError(t, err)
	exerciseOpsMetrics(m)
	_, err = NewOpsMetrics(reg)
	require.Error(t, err)
	var duplicate prometheus.AlreadyRegisteredError
	require.True(t, errors.As(err, &duplicate))
	got, err := reg.Gather()
	require.NoError(t, err)
	require.Len(t, got, 27)
	got, err = empty.Gather()
	require.NoError(t, err)
	require.Empty(t, got)
	_, err = NewOpsMetrics(nil)
	require.Error(t, err)
	// A conflict late in registration must roll back only the new collectors.
	partial := prometheus.NewRegistry()
	existing := prometheus.NewCounterVec(prometheus.CounterOpts{Name: "sub2api_gateway_requests_total", Help: "Finished gateway requests, including zero-attempt failures."}, []string{"result", "failure_reason"})
	require.NoError(t, partial.Register(existing))
	_, err = NewOpsMetrics(partial)
	require.Error(t, err)
	require.Contains(t, err.Error(), "M-10")
	require.True(t, partial.Unregister(existing))
	_, err = NewOpsMetrics(partial)
	require.NoError(t, err)
}

func TestOpsPromptCacheMissBoundaries(t *testing.T) {
	for _, tc := range []struct {
		name                  string
		input, read, creation int
		continued             bool
		severity              string
	}{
		{"cold", 819_200, 0, 0, false, ""},
		{"small", 99_999, 0, 0, true, ""},
		{"cache fill", 100_000, 0, 20_000, true, ""},
		{"zero", 100_000, 0, 0, true, "zero"},
		{"collapse", 809_216, 9_984, 0, true, "low_prefix"},
		{"just below ten percent", 90_001, 10_000, 0, true, "low_prefix"},
		{"ten percent", 90_000, 10_000, 0, true, ""},
		{"healthy", 100, 819_200, 0, true, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			reg := prometheus.NewPedanticRegistry()
			m, err := NewOpsMetrics(reg)
			require.NoError(t, err)
			m.RecordPromptCache("/v1/chat/completions", "private-CODEX-gpt", tc.input, tc.read, tc.creation, tc.continued)
			all := readRecorderMetrics(t, reg)
			for kind, count := range map[string]int{"input": tc.input, "cache_read": tc.read, "cache_creation": tc.creation} {
				labels := map[string]string{"endpoint_class": "chat", "model_class": "codex", "kind": kind}
				require.EqualValues(t, count, metricWithLabels(t, all, "sub2api_prompt_cache_tokens_total", labels).counter)
			}
			const misses = "sub2api_hot_cache_miss_total"
			if tc.severity == "" {
				require.Empty(t, all[misses])
				return
			}
			require.Len(t, all[misses], 1)
			labels := map[string]string{"endpoint_class": "chat", "model_class": "codex", "severity": tc.severity}
			require.EqualValues(t, 1, metricWithLabels(t, all, misses, labels).counter)
		})
	}
}

func TestOpsNativeHistogramScrape(t *testing.T) {
	reg, baseline := NewRegistry()
	m, err := NewOpsMetrics(reg)
	require.NoError(t, err)
	exerciseOpsMetrics(m)
	baseline.RequestDuration.WithLabelValues("POST", "/v1/messages", "sse").Observe(.25)
	handler := newMetricsHTTPHandler(reg).Handler
	scrape := func(accept string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodGet, "/metrics", nil)
		req.Header.Set("Accept", accept)
		w := httptest.NewRecorder()
		handler.ServeHTTP(w, req)
		require.Equal(t, http.StatusOK, w.Code)
		return w
	}
	want := map[string]int{
		"sub2api_request_phase_seconds":            len(OpsDurationBuckets()),
		"sub2api_gateway_request_duration_seconds": len(RequestDurationBuckets()),
		"sub2api_upstream_ttft_seconds":            len(OpsDurationBuckets()),
		"sub2api_request_body_bytes":               len(OpsBodyBuckets()),
		RequestDurationName:                        len(RequestDurationBuckets()),
		"sub2api_first_content_token_seconds":      0,
	}
	w := scrape("text/plain")
	for name, finite := range want {
		count := 0
		for _, line := range strings.Split(w.Body.String(), "\n") {
			// The text encoder synthesizes +Inf for every histogram.
			if strings.HasPrefix(line, name+"_bucket{") && !strings.Contains(line, `le="+Inf"`) {
				count++
			}
		}
		require.Equal(t, finite, count, name)
	}
	w = scrape("application/vnd.google.protobuf; proto=io.prometheus.client.MetricFamily; encoding=delimited")
	require.Contains(t, w.Header().Get("Content-Type"), "application/vnd.google.protobuf")
	decoder := expfmt.NewDecoder(w.Body, expfmt.ResponseFormat(w.Header()))
	for {
		family := &dto.MetricFamily{}
		err := decoder.Decode(family)
		if err == io.EOF {
			break
		}
		require.NoError(t, err)
		name := family.GetName()
		if finite, ok := want[name]; ok {
			require.Len(t, family.Metric, 1)
			h := family.Metric[0].GetHistogram()
			require.NotNil(t, h.Schema, name)
			require.NotEmpty(t, h.PositiveSpan, name)
			require.Len(t, h.Bucket, finite, name)
			delete(want, name)
		}
	}
	require.Empty(t, want)
}
