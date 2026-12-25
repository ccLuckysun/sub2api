package monitoring

import (
	"fmt"
	"time"

	"github.com/prometheus/client_golang/prometheus"
)

const (
	opsNativeHistogramBucketFactor     = 1.1
	opsNativeHistogramMaxBucketNumber  = uint32(160)
	opsNativeHistogramMinResetDuration = time.Hour
)

func opsHistogramOpts(name, help string, buckets []float64) prometheus.HistogramOpts {
	return prometheus.HistogramOpts{
		Name: name, Help: help, Buckets: buckets,
		NativeHistogramBucketFactor:     opsNativeHistogramBucketFactor,
		NativeHistogramMaxBucketNumber:  opsNativeHistogramMaxBucketNumber,
		NativeHistogramMinResetDuration: opsNativeHistogramMinResetDuration,
	}
}

// OpsDurationBuckets returns the explicit M-1/M-11 finite boundaries in seconds.
func OpsDurationBuckets() []float64 {
	return []float64{0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60}
}

// OpsBodyBuckets returns the explicit M-3 finite boundaries in bytes.
func OpsBodyBuckets() []float64 {
	return []float64{1024, 4096, 16384, 65536, 262144, 1048576, 4194304, 16777216, 67108864, 268435456}
}

// OpsMetrics holds V2 collectors registered exclusively with the supplied
// registerer. Callers must use the bounded labels defined by the V2 contract.
type OpsMetrics struct {
	RequestPhase              *prometheus.HistogramVec
	OpsRecordedRequests       *prometheus.CounterVec
	TransferBytes             *prometheus.CounterVec
	RequestBody               *prometheus.HistogramVec
	UpstreamRequests          *prometheus.CounterVec
	ModelRequests             *prometheus.CounterVec
	Attempts                  *prometheus.CounterVec
	AccountSwitches           prometheus.Counter
	ClientAbort               *prometheus.CounterVec
	Coverage                  *prometheus.GaugeVec
	GatewayRequests           *prometheus.CounterVec
	UpstreamTTFT              *prometheus.HistogramVec
	GatewayRequestDuration    *prometheus.HistogramVec
	FirstContentToken         *prometheus.HistogramVec
	RequestPhaseMax           *prometheus.GaugeVec
	RequestBodyMax            *prometheus.GaugeVec
	FirstContentTokenMax      *prometheus.GaugeVec
	AppDBConnections          *prometheus.GaugeVec
	AppRedisUp                prometheus.Gauge
	AppAccountsActive         prometheus.Gauge
	AppAccountsConcurrencyCap prometheus.Gauge
	AppConcurrencyQueueDepth  prometheus.Gauge
	WSActiveConnections       *prometheus.GaugeVec
	WSConnectionsTotal        *prometheus.CounterVec
	PromptCacheTokens         *prometheus.CounterVec
	HotCacheMiss              *prometheus.CounterVec
	CodexTurnStateEvents      *prometheus.CounterVec
}

// NewOpsMetrics registers the V2 collectors without touching the default registry.
// Registration failures (including duplicates) return errors, never panic.
// Collectors registered by this call are removed if a later registration fails.
func NewOpsMetrics(reg prometheus.Registerer) (*OpsMetrics, error) {
	if reg == nil {
		return nil, fmt.Errorf("ops metrics: nil registerer")
	}
	m := &OpsMetrics{
		OpsRecordedRequests:       prometheus.NewCounterVec(prometheus.CounterOpts{Name: "sub2api_ops_recorded_requests_total", Help: "Total HTTP requests and WebSocket turns with recorded request phases, by transport."}, []string{"transport"}),
		RequestPhase:              prometheus.NewHistogramVec(opsHistogramOpts("sub2api_request_phase_seconds", "Gateway request phase durations in seconds; headers_end overlaps other phases.", OpsDurationBuckets()), []string{"phase", "endpoint_class"}),
		TransferBytes:             prometheus.NewCounterVec(prometheus.CounterOpts{Name: "sub2api_transfer_bytes_total", Help: "Actual transferred bytes by direction."}, []string{"direction"}),
		RequestBody:               prometheus.NewHistogramVec(opsHistogramOpts("sub2api_request_body_bytes", "Actual request body bytes read, including partial reads.", OpsBodyBuckets()), []string{"endpoint_class"}),
		UpstreamRequests:          prometheus.NewCounterVec(prometheus.CounterOpts{Name: "sub2api_upstream_requests_total", Help: "Finished logical upstream attempts."}, []string{"account", "result", "failure_reason"}),
		ModelRequests:             prometheus.NewCounterVec(prometheus.CounterOpts{Name: "sub2api_model_requests_total", Help: "Finished logical upstream attempts by original request model class."}, []string{"model_class", "result"}),
		Attempts:                  prometheus.NewCounterVec(prometheus.CounterOpts{Name: "sub2api_attempts_total", Help: "Gateway requests by attempt outcome."}, []string{"outcome"}),
		AccountSwitches:           prometheus.NewCounter(prometheus.CounterOpts{Name: "sub2api_account_switches_total", Help: "Cross-account switches, excluding same-account retries."}),
		ClientAbort:               prometheus.NewCounterVec(prometheus.CounterOpts{Name: "sub2api_client_abort_total", Help: "Client cancellations by request stage."}, []string{"stage"}),
		Coverage:                  prometheus.NewGaugeVec(prometheus.GaugeOpts{Name: "sub2api_metric_coverage_ratio", Help: "Rolling gateway instrumentation coverage; -1 means no samples."}, []string{"kind"}),
		GatewayRequests:           prometheus.NewCounterVec(prometheus.CounterOpts{Name: "sub2api_gateway_requests_total", Help: "Finished gateway requests, including zero-attempt failures."}, []string{"result", "failure_reason"}),
		UpstreamTTFT:              prometheus.NewHistogramVec(opsHistogramOpts("sub2api_upstream_ttft_seconds", "Final consumed response first-byte latency per logical attempt.", OpsDurationBuckets()), []string{"account", "endpoint_class"}),
		GatewayRequestDuration:    prometheus.NewHistogramVec(opsHistogramOpts("sub2api_gateway_request_duration_seconds", "Total gateway request duration in seconds across the six exclusive phases.", RequestDurationBuckets()), []string{"endpoint_class"}),
		FirstContentToken:         prometheus.NewHistogramVec(opsHistogramOpts("sub2api_first_content_token_seconds", "End-to-end latency from gateway request entry to first non-empty content token in seconds (native histogram).", nil), []string{"endpoint_class"}),
		RequestPhaseMax:           prometheus.NewGaugeVec(prometheus.GaugeOpts{Name: "sub2api_request_phase_max_seconds", Help: "Rolling 1-minute max duration per gateway request phase and endpoint class in seconds."}, []string{"phase", "endpoint_class"}),
		RequestBodyMax:            prometheus.NewGaugeVec(prometheus.GaugeOpts{Name: "sub2api_request_body_max_bytes", Help: "Rolling 1-minute max observed request body size per endpoint class in bytes."}, []string{"endpoint_class"}),
		FirstContentTokenMax:      prometheus.NewGaugeVec(prometheus.GaugeOpts{Name: "sub2api_first_content_token_max_seconds", Help: "Rolling 1-minute max end-to-end first content token latency per endpoint class in seconds."}, []string{"endpoint_class"}),
		AppDBConnections:          prometheus.NewGaugeVec(prometheus.GaugeOpts{Name: "sub2api_app_db_connections", Help: "Current database connection pool counts by state."}, []string{"state"}),
		AppRedisUp:                prometheus.NewGauge(prometheus.GaugeOpts{Name: "sub2api_app_redis_up", Help: "Whether Redis ping succeeded (1 = up, 0 = down)."}),
		AppAccountsActive:         prometheus.NewGauge(prometheus.GaugeOpts{Name: "sub2api_app_accounts_active", Help: "Number of active non-deleted upstream accounts."}),
		AppAccountsConcurrencyCap: prometheus.NewGauge(prometheus.GaugeOpts{Name: "sub2api_app_accounts_concurrency_capacity", Help: "Total configured concurrency capacity across active non-deleted upstream accounts."}),
		AppConcurrencyQueueDepth:  prometheus.NewGauge(prometheus.GaugeOpts{Name: "sub2api_app_concurrency_queue_depth", Help: "Latest observed concurrency queue depth."}),
		WSActiveConnections:       prometheus.NewGaugeVec(prometheus.GaugeOpts{Name: "sub2api_ws_active_connections", Help: "Current active gateway WebSocket connections by endpoint."}, []string{"endpoint"}),
		WSConnectionsTotal:        prometheus.NewCounterVec(prometheus.CounterOpts{Name: "sub2api_ws_connections_total", Help: "Total gateway WebSocket connections by endpoint and outcome."}, []string{"endpoint", "outcome"}),
		PromptCacheTokens: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "sub2api_prompt_cache_tokens_total",
			Help: "Prompt tokens in mutually exclusive input (uncached), cache_read and cache_creation buckets.",
		}, []string{"endpoint_class", "model_class", "kind"}),
		HotCacheMiss: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "sub2api_hot_cache_miss_total",
			Help: "Continued prompts of at least 100000 tokens with no cache writes and a cache read share of zero (zero) or between 0% and 10% exclusive (low_prefix).",
		}, []string{"endpoint_class", "model_class", "severity"}),
		CodexTurnStateEvents: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "sub2api_codex_turn_state_events_total",
			Help: "Codex turn state captured from upstream, replayed or missing on outbound requests, or stripped for account mismatch.",
		}, []string{"endpoint_class", "action"}),
	}
	collectors := []prometheus.Collector{
		m.RequestPhase,
		m.TransferBytes,
		m.RequestBody,
		m.UpstreamRequests,
		m.ModelRequests,
		m.Attempts,
		m.AccountSwitches,
		m.ClientAbort,
		m.Coverage,
		m.GatewayRequests,
		m.UpstreamTTFT,
		m.GatewayRequestDuration,
		m.AppDBConnections,
		m.AppRedisUp,
		m.AppAccountsActive,
		m.AppAccountsConcurrencyCap,
		m.AppConcurrencyQueueDepth,
		m.WSActiveConnections,
		m.WSConnectionsTotal,
		m.FirstContentToken,
		m.RequestPhaseMax,
		m.RequestBodyMax,
		m.FirstContentTokenMax,
		m.OpsRecordedRequests,
		m.PromptCacheTokens,
		m.HotCacheMiss,
		m.CodexTurnStateEvents,
	}
	for i, c := range collectors {
		if err := reg.Register(c); err != nil {
			for _, added := range collectors[:i] {
				reg.Unregister(added)
			}
			return nil, fmt.Errorf("register ops metric M-%d: %w", i+1, err)
		}
	}
	for _, kind := range []string{"request", "account", "bytes", "user", "body_bytes"} {
		m.Coverage.WithLabelValues(kind).Set(-1)
	}
	for _, state := range []string{"active", "idle"} {
		m.AppDBConnections.WithLabelValues(state).Set(0)
	}
	for _, endpoint := range []string{"responses", "realtime", "live"} {
		m.WSActiveConnections.WithLabelValues(endpoint).Set(0)
		for _, outcome := range []string{"connected", "closed_normal", "closed_error", "rejected", "handshake_failed"} {
			m.WSConnectionsTotal.WithLabelValues(endpoint, outcome).Add(0)
		}
	}
	return m, nil
}

// RecordPromptCache observes disjoint billing buckets. A sticky selection or a
// later WS turn signals reuse. A cache write may be a legitimate initial fill.
func (m *OpsMetrics) RecordPromptCache(path, model string, input, read, creation int, continued bool) {
	if m == nil || input < 0 || read < 0 || creation < 0 || (input == 0 && read == 0 && creation == 0) {
		return
	}
	endpoint, class := EndpointClass(path), ModelClass(model)
	if m.PromptCacheTokens != nil {
		m.PromptCacheTokens.WithLabelValues(endpoint, class, "input").Add(float64(input))
		m.PromptCacheTokens.WithLabelValues(endpoint, class, "cache_read").Add(float64(read))
		m.PromptCacheTokens.WithLabelValues(endpoint, class, "cache_creation").Add(float64(creation))
	}
	const minHotPromptTokens = 100_000
	total := input + read
	if m.HotCacheMiss == nil || !continued || creation != 0 || total < minHotPromptTokens {
		return
	}
	switch {
	case read == 0:
		m.HotCacheMiss.WithLabelValues(endpoint, class, "zero").Inc()
	case read <= (total-1)/10: // Strictly below 10%, without multiplying large token counts.
		m.HotCacheMiss.WithLabelValues(endpoint, class, "low_prefix").Inc()
	}
}

// RecordAppState updates the five application/infrastructure state gauges.
func (m *OpsMetrics) RecordAppState(s AppStateSnapshot) {
	if m == nil {
		return
	}
	if m.AppDBConnections != nil {
		m.AppDBConnections.WithLabelValues("active").Set(float64(s.DBActiveConnections))
		m.AppDBConnections.WithLabelValues("idle").Set(float64(s.DBIdleConnections))
	}
	if m.AppRedisUp != nil {
		if s.RedisUp {
			m.AppRedisUp.Set(1)
		} else {
			m.AppRedisUp.Set(0)
		}
	}
	if m.AppAccountsActive != nil {
		m.AppAccountsActive.Set(float64(s.AccountsActive))
	}
	if m.AppAccountsConcurrencyCap != nil {
		m.AppAccountsConcurrencyCap.Set(float64(s.AccountsConcurrencyCapacity))
	}
	if m.AppConcurrencyQueueDepth != nil {
		m.AppConcurrencyQueueDepth.Set(float64(s.ConcurrencyQueueDepth))
	}
}
