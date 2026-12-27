package monitoring

import (
	"context"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/prometheus/client_golang/prometheus"
)

// OpsRequestMeta holds request/sample metadata. Raw values never become metric
// labels: Model and Endpoint are classified and account names use the snapshot.
// ClientRequestID is the ctxkey.ClientRequestID correlation UUID used by the
// usage_logs billing id; RequestID remains the inbound request id.
// AttachMeta replaces this value, so callers should supply the complete metadata.
type OpsRequestMeta struct {
	RequestID                                string
	ClientRequestID                          string
	HTTPMethod                               string
	UserID, APIKeyID, AccountID, GroupID     int64
	UserEmail, APIKeyName, APIKeyMasked      string
	AccountName, GroupName                   string
	Platform, Model, Endpoint, EndpointClass string
}

// FinalizeInput carries the final response status and request facts from middleware.
type FinalizeInput struct {
	Status     int
	Panic      bool
	BodyAbsent bool // Original inbound request had no body.
}

type opsTurnFactoryKey struct{}
type opsTurnFactory struct {
	metrics *OpsMetrics
	path    string
}
type opsBaseMetaKey struct{}
type opsWSEligibleTurnCounterKey struct{}

// WithOpsWSEligibleTurnCounter attaches the baseline counter to a WS session.
func WithOpsWSEligibleTurnCounter(ctx context.Context, counter prometheus.Counter) context.Context {
	if ctx == nil {
		ctx = context.Background()
	}
	return context.WithValue(ctx, opsWSEligibleTurnCounterKey{}, counter)
}

// RecordOpsWSEligibleTurn counts one eligible turn independently of V2 recording.
func RecordOpsWSEligibleTurn(ctx context.Context) {
	if ctx == nil {
		return
	}
	safeBodyObserve(func() {
		if counter, _ := ctx.Value(opsWSEligibleTurnCounterKey{}).(prometheus.Counter); counter != nil {
			counter.Inc()
		}
	})
}

// WithOpsTurnFactory configures per-turn recording without opening a request.
func WithOpsTurnFactory(ctx context.Context, m *OpsMetrics, routePath string) context.Context {
	if ctx == nil {
		ctx = context.Background()
	}
	return context.WithValue(ctx, opsTurnFactoryKey{}, opsTurnFactory{metrics: m, path: routePath})
}

// WithOpsBaseMeta stores the session metadata inherited by each new turn.
func WithOpsBaseMeta(ctx context.Context, meta OpsRequestMeta) context.Context {
	if ctx == nil {
		ctx = context.Background()
	}
	base, _ := ctx.Value(opsBaseMetaKey{}).(OpsRequestMeta)
	base.merge(meta)
	return context.WithValue(ctx, opsBaseMetaKey{}, base)
}

// BeginWSTurnRecorder borrows an existing recorder or opens a turn using the
// session factory. Only an owning caller should finalize the returned recorder.
func BeginWSTurnRecorder(ctx context.Context, fallbackPath string) (turnCtx context.Context, rec *OpsRecorder, owned bool) {
	if ctx == nil {
		ctx = context.Background()
	}
	if existing := RecorderFromContext(ctx); existing != nil {
		return ctx, existing, false
	}
	factory, _ := ctx.Value(opsTurnFactoryKey{}).(opsTurnFactory)
	if factory.metrics == nil {
		return ctx, nil, false
	}
	path := factory.path
	if path == "" {
		path = fallbackPath
	}
	turnCtx = ctx
	safeBodyObserve(func() {
		turnCtx, rec = beginGatewayRequestWithTransport(ctx, path, factory.metrics, time.Now, "ws")
		if meta, ok := ctx.Value(opsBaseMetaKey{}).(OpsRequestMeta); ok {
			rec.MergeMeta(meta)
		}
	})
	return turnCtx, rec, rec != nil
}

type attemptContextKey struct{}

type windowMaxContextKey struct{}

// WithOpsWindowMax attaches the shared minute maxima to new gateway recorders.
func WithOpsWindowMax(ctx context.Context, windowMax *OpsWindowMax) context.Context {
	if ctx == nil {
		ctx = context.Background()
	}
	return context.WithValue(ctx, windowMaxContextKey{}, windowMax)
}

type recorderContextKey struct{}
type recorderDependenciesKey struct{}
type recorderDependencies struct {
	accounts *AccountLabels
	coverage *OpsCoverage
	sink     OpsSampleSink
}

// WithOpsRecorderDependencies supplies the immutable startup account snapshot
// and shared coverage accumulator without global state. It does not create a
// Recorder. A missing snapshot maps every account to unknown.
func WithOpsRecorderDependencies(ctx context.Context, accounts *AccountLabels, coverage *OpsCoverage, sinks ...OpsSampleSink) context.Context {
	if ctx == nil {
		ctx = context.Background()
	}
	var sink OpsSampleSink
	if len(sinks) > 0 {
		sink = sinks[0]
	}
	return context.WithValue(ctx, recorderDependenciesKey{}, recorderDependencies{accounts, coverage, sink})
}

// BeginGatewayRequest creates an enabled recorder; nil metrics means disabled.
// The returned context must be propagated to the request/application layer.
func BeginGatewayRequest(ctx context.Context, path string, m *OpsMetrics) (context.Context, *OpsRecorder) {
	return beginGatewayRequestAt(ctx, path, m, time.Now)
}

func beginGatewayRequestAt(ctx context.Context, path string, m *OpsMetrics, now func() time.Time) (context.Context, *OpsRecorder) {
	return beginGatewayRequestWithTransport(ctx, path, m, now, "http")
}

func beginGatewayRequestWithTransport(ctx context.Context, path string, m *OpsMetrics, now func() time.Time, transport string) (context.Context, *OpsRecorder) {
	if ctx == nil {
		ctx = context.Background()
	}
	if m == nil {
		return ctx, nil
	}
	if now == nil {
		now = time.Now
	}
	deps, _ := ctx.Value(recorderDependenciesKey{}).(recorderDependencies)
	entry := now()
	r := &OpsRecorder{sampleSink: deps.sink, internalRequestID: fmt.Sprintf("internal-%d-%d", entry.UnixNano(), opsRequestSequence.Add(1)), metrics: m, now: now, entry: entry, path: path, accounts: deps.accounts, coverage: deps.coverage, bytes: make(map[string]byteObservation)}
	r.windowMax, _ = ctx.Value(windowMaxContextKey{}).(*OpsWindowMax)
	r.transport = transport
	r.coverageToken = r.coverage.entry()
	return context.WithValue(ctx, recorderContextKey{}, r), r
}

// RecorderFromContext returns nil for disabled or unrelated contexts.
func RecorderFromContext(ctx context.Context) *OpsRecorder {
	if ctx == nil {
		return nil
	}
	r, _ := ctx.Value(recorderContextKey{}).(*OpsRecorder)
	return r
}

type usageMetricsKey struct{}

// WithUsageMetrics carries only the shared collectors into a detached billing
// task. The request recorder and its metadata stay on the request goroutine.
func WithUsageMetrics(ctx context.Context, metrics *OpsMetrics) context.Context {
	if ctx == nil {
		ctx = context.Background()
	}
	if metrics == nil {
		return ctx
	}
	return context.WithValue(ctx, usageMetricsKey{}, metrics)
}

// UsageMetricsFromContext supports both detached and inline usage recording.
func UsageMetricsFromContext(ctx context.Context) *OpsMetrics {
	if ctx == nil {
		return nil
	}
	if m, ok := ctx.Value(usageMetricsKey{}).(*OpsMetrics); ok {
		return m
	}
	if r := RecorderFromContext(ctx); r != nil {
		return r.metrics
	}
	return nil
}

// RecordCodexTurnState accepts only the four actions in the metric contract.
func (r *OpsRecorder) RecordCodexTurnState(action string) {
	if r == nil || r.metrics == nil || r.metrics.CodexTurnStateEvents == nil {
		return
	}
	switch action {
	case "captured", "replayed", "missing", "stripped_mismatch":
	default:
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if !r.finalized {
		r.metrics.CodexTurnStateEvents.WithLabelValues(r.endpointClass(), action).Inc()
	}
}

// WithAttempt carries one application-level attempt through request contexts.
// A nil attempt explicitly masks an inherited handle; nil ctx uses Background.
func WithAttempt(ctx context.Context, a *OpsAttempt) context.Context {
	if ctx == nil {
		ctx = context.Background()
	}
	return context.WithValue(ctx, attemptContextKey{}, a)
}

// AttemptFromContext returns nil for disabled, unrelated, or nil contexts.
func AttemptFromContext(ctx context.Context) *OpsAttempt {
	if ctx == nil {
		return nil
	}
	attempt, _ := ctx.Value(attemptContextKey{}).(*OpsAttempt)
	return attempt
}

var opsRequestSequence atomic.Uint64

// The legacy Node field holds the hostname (pod in Kubernetes).
var opsClusterNode = os.Getenv("NODE_NAME")

var opsSampleNode = func() string {
	name, err := os.Hostname()
	if err != nil || name == "" {
		return "unknown"
	}
	return name
}()

type byteObservation struct {
	n      int64
	status string
}

// OpsRecorder serializes request and attempt events with a single mutex. It
// never reads bodies, starts goroutines, waits for usage, or recovers panics.
// Finalize is a cutoff: later events (including async MarkFinish) are ignored.
type OpsRecorder struct {
	mu                           sync.Mutex
	metrics                      *OpsMetrics
	sampleSink                   OpsSampleSink
	internalRequestID            string
	now                          func() time.Time
	entry                        time.Time
	path                         string
	transport                    string
	meta                         OpsRequestMeta
	httpMethod                   string
	errorMessage                 string
	upstreamStatus               int
	upstreamErrorCode            string
	errorAttemptIdx              int
	accounts                     *AccountLabels
	coverage                     *OpsCoverage
	windowMax                    *OpsWindowMax
	firstContentTokenMarked      bool
	firstContentTokenAt          time.Time
	activeResp                   *OpsResponse
	coverageToken                CoverageToken
	finalized                    bool
	bodyMarked                   bool
	bodyAt                       time.Time
	bodyStatus                   string
	declared                     int64
	firstSend                    time.Time
	wait                         time.Duration
	finishAt                     time.Time
	failureAt                    time.Time
	failureResult, failureReason string
	abortStage                   string
	abortAt                      time.Time
	aborts                       map[string]bool
	bytes                        map[string]byteObservation
	attempts                     []*OpsAttempt
	initialAccountID             int64
	accountSwitches              int
	cooldownTriggered            atomic.Bool
	streamFailure                bool
}

func (r *OpsRecorder) AttachMeta(m OpsRequestMeta) {
	if r == nil {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if !r.finalized {
		r.meta = m
	}
}

// MergeMeta incrementally enriches r.meta with non-empty strings and non-zero
// IDs without clearing fields already populated by earlier layers.
func (r *OpsRecorder) MergeMeta(m OpsRequestMeta) {
	if r == nil {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.finalized {
		return
	}
	r.meta.merge(m)
	if strings.TrimSpace(m.HTTPMethod) != "" {
		r.httpMethod = r.meta.HTTPMethod
	}
}

func (base *OpsRequestMeta) merge(m OpsRequestMeta) {
	mergeNonEmptyString(&base.RequestID, m.RequestID)
	mergeNonEmptyString(&base.ClientRequestID, m.ClientRequestID)
	if method := strings.ToUpper(strings.TrimSpace(m.HTTPMethod)); method != "" {
		base.HTTPMethod = method
	}
	mergeNonZeroID(&base.UserID, m.UserID)
	mergeNonZeroID(&base.APIKeyID, m.APIKeyID)
	mergeNonZeroID(&base.AccountID, m.AccountID)
	mergeNonZeroID(&base.GroupID, m.GroupID)
	mergeNonEmptyString(&base.UserEmail, m.UserEmail)
	mergeNonEmptyString(&base.APIKeyName, m.APIKeyName)
	mergeNonEmptyString(&base.APIKeyMasked, m.APIKeyMasked)
	mergeNonEmptyString(&base.AccountName, m.AccountName)
	mergeNonEmptyString(&base.GroupName, m.GroupName)
	mergeNonEmptyString(&base.Platform, m.Platform)
	mergeNonEmptyString(&base.Model, m.Model)
	endpointUpdated := false
	if ep := strings.TrimSpace(m.Endpoint); ep != "" {
		base.Endpoint = ep
		endpointUpdated = true
	}
	if cls := strings.TrimSpace(m.EndpointClass); cls != "" {
		base.EndpointClass = cls
	} else if endpointUpdated && base.EndpointClass == "" {
		base.EndpointClass = EndpointClass(base.Endpoint)
	}
}

func mergeNonEmptyString(dst *string, src string) {
	if s := strings.TrimSpace(src); s != "" {
		*dst = s
	}
}

func mergeNonZeroID(dst *int64, src int64) {
	if src != 0 {
		*dst = src
	}
}

// MergeMetaIfMissing fills only currently empty/zero metadata fields on r.meta
// without overwriting attribution already set by an active fallback or route.
func (r *OpsRecorder) MergeMetaIfMissing(m OpsRequestMeta) {
	if r == nil {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.finalized {
		return
	}
	mergeMissingString(&r.meta.RequestID, m.RequestID)
	mergeMissingString(&r.meta.ClientRequestID, m.ClientRequestID)
	if r.httpMethod == "" {
		if method := strings.ToUpper(strings.TrimSpace(m.HTTPMethod)); method != "" {
			r.httpMethod = method
			r.meta.HTTPMethod = method
		}
	}
	mergeMissingID(&r.meta.UserID, m.UserID)
	mergeMissingID(&r.meta.APIKeyID, m.APIKeyID)
	mergeMissingID(&r.meta.AccountID, m.AccountID)
	mergeMissingID(&r.meta.GroupID, m.GroupID)
	mergeMissingString(&r.meta.UserEmail, m.UserEmail)
	mergeMissingString(&r.meta.APIKeyName, m.APIKeyName)
	mergeMissingString(&r.meta.APIKeyMasked, m.APIKeyMasked)
	mergeMissingString(&r.meta.AccountName, m.AccountName)
	mergeMissingString(&r.meta.GroupName, m.GroupName)
	mergeMissingString(&r.meta.Platform, m.Platform)
	mergeMissingString(&r.meta.Model, m.Model)
	if strings.TrimSpace(r.meta.Endpoint) == "" {
		if ep := strings.TrimSpace(m.Endpoint); ep != "" {
			r.meta.Endpoint = ep
		}
	}
	if strings.TrimSpace(r.meta.EndpointClass) == "" {
		if cls := strings.TrimSpace(m.EndpointClass); cls != "" {
			r.meta.EndpointClass = cls
		} else if r.meta.Endpoint != "" {
			r.meta.EndpointClass = EndpointClass(r.meta.Endpoint)
		}
	}
}

func mergeMissingString(dst *string, src string) {
	if strings.TrimSpace(*dst) != "" {
		return
	}
	if s := strings.TrimSpace(src); s != "" {
		*dst = s
	}
}

func mergeMissingID(dst *int64, src int64) {
	if *dst == 0 && src != 0 {
		*dst = src
	}
}

// SetHTTPMethod records the inbound HTTP method on the recorder outside r.meta
// so wholesale AttachMeta calls cannot wipe it.
func (r *OpsRecorder) SetHTTPMethod(method string) {
	if r == nil {
		return
	}
	normalized := strings.ToUpper(strings.TrimSpace(method))
	if normalized == "" {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if !r.finalized {
		r.httpMethod = normalized
		r.meta.HTTPMethod = normalized
	}
}

// ClassifyStreamFailure maps an in-band HTTP 200 stream error onto a
// canonical (result, failure_reason, evidence) tuple.
func ClassifyStreamFailure(upstreamStatus, intendedStatus int, errCode string) (string, string, FailureEvidence) {
	code := sanitizeOpsErrorCode(errCode)
	if upstreamStatus >= 400 {
		ev := FailureEvidence{StatusCode: upstreamStatus, Stage: "body", UpstreamCode: code}
		return "upstream_error", ClassifyFailure("upstream_error", ev), ev
	}
	if intendedStatus >= 400 {
		res, reason := ClassifyRejectedStatus(intendedStatus)
		return res, reason, FailureEvidence{}
	}
	if code != "" {
		ev := FailureEvidence{StatusCode: http.StatusOK, Stage: "body", UpstreamCode: code}
		if reason := ClassifyFailure("upstream_error", ev); reason != "unknown" {
			return "upstream_error", reason, ev
		}
	}
	return "gateway_error", "unknown", FailureEvidence{}
}

// RecordErrorDetails records error message/upstream status/code onto the
// recorder. Secrets in message and code are redacted and truncated. Errors are
// scoped per attempt index so details never bleed across failover attempts; within
// the same attempt upstream errors (upstreamStatus > 0) win over generic gateway
// wrappers while generic errors (upstreamStatus <= 0) keep the first message.
func (r *OpsRecorder) RecordErrorDetails(message string, upstreamStatus int, upstreamErrorCode string) {
	if r == nil {
		return
	}
	msg := sanitizeOpsErrorMessage(message)
	code := sanitizeOpsErrorCode(upstreamErrorCode)
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.finalized {
		return
	}
	attemptIdx := len(r.attempts)
	if attemptIdx > r.errorAttemptIdx && (upstreamStatus > 0 || msg != "" || code != "") {
		r.upstreamStatus = 0
		r.upstreamErrorCode = ""
		r.errorMessage = ""
		r.errorAttemptIdx = attemptIdx
	}
	if upstreamStatus > 0 {
		if r.upstreamStatus != upstreamStatus && code == "" {
			r.upstreamErrorCode = ""
		}
		r.upstreamStatus = upstreamStatus
		if code != "" {
			r.upstreamErrorCode = code
		}
		if msg != "" {
			r.errorMessage = msg
		}
		return
	}
	if msg != "" && r.errorMessage == "" {
		r.errorMessage = msg
	}
	if code != "" && r.upstreamErrorCode == "" && r.upstreamStatus == 0 {
		r.upstreamErrorCode = code
	}
}

// RecordFallbackErrorDetails records upstream error details from Gin context
// fallback without letting an earlier attempt's HTTP status overwrite a newer
// attempt's transport failure (which has no HTTP status).
func (r *OpsRecorder) RecordFallbackErrorDetails(message string, upstreamStatus int, upstreamErrorCode string) {
	if r == nil {
		return
	}
	r.mu.Lock()
	if r.finalized {
		r.mu.Unlock()
		return
	}
	if len(r.attempts) > 0 && r.errorAttemptIdx == len(r.attempts) &&
		r.upstreamStatus == 0 && r.errorMessage != "" &&
		r.attempts[len(r.attempts)-1].response().status == 0 && (upstreamStatus > 0 || upstreamErrorCode != "") {
		r.mu.Unlock()
		return
	}
	r.mu.Unlock()
	r.RecordErrorDetails(message, upstreamStatus, upstreamErrorCode)
}

func (r *OpsRecorder) MarkBodyRead(n, declared int64, status string) {
	if r == nil {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.finalized || r.bodyMarked {
		slog.Debug("ops: duplicate/late MarkBodyRead ignored")
		return
	}
	if n < 0 {
		n = 0
	}
	r.bodyMarked = true
	r.bodyAt = r.now()
	r.bodyStatus = byteStatus(status)
	r.declared = declared
	r.addBytes("in_wire", n, status)
	cls := r.endpointClass()
	r.windowMax.ObserveBodyBytes(cls, float64(n))
	if r.metrics.RequestBody != nil {
		r.metrics.RequestBody.WithLabelValues(cls).Observe(float64(n))
	}
}

func (r *OpsRecorder) endpoint() string {
	if r.meta.Endpoint != "" {
		return r.meta.Endpoint
	}
	return r.path
}

func (r *OpsRecorder) endpointClass() string {
	if cls := strings.TrimSpace(r.meta.EndpointClass); cls != "" {
		return boundedEndpointClass(strings.ToLower(cls))
	}
	return EndpointClass(r.endpoint())
}

func boundedEndpointClass(cls string) string {
	switch cls {
	case "responses", "chat", "embeddings", "images":
		return cls
	default:
		return "other"
	}
}

// MarkFirstContentToken records the first meaningful streaming chunk at request scope.
func (r *OpsRecorder) MarkFirstContentToken() {
	if r == nil {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if !r.finalized && !r.firstContentTokenMarked {
		r.firstContentTokenAt = r.now()
		r.firstContentTokenMarked = true
	}
}

// BeginResponse activates one physical send's response for a protocol-only stream.
func (r *OpsRecorder) BeginResponse(handle *OpsResponse) *OpsResponse {
	if r == nil {
		return nil
	}
	return r.beginResponse(handle, false)
}

// beginResponse binds the decoded body to its physical identity. Only the
// latest response supplies the status of the cumulative upstream byte count.
func (r *OpsRecorder) beginResponse(handle *OpsResponse, httpBody bool) *OpsResponse {
	r.mu.Lock()
	defer r.mu.Unlock()
	if handle == nil || handle.owner != r || handle.bodyBound {
		// A raw second body cannot reuse the first body's protocol signals.
		handle = &OpsResponse{owner: r}
	}
	handle.bodyBound = true
	handle.httpBody = httpBody
	if !r.finalized && r.activeResp != handle {
		r.activeResp = handle
		if handle.completed && r.abortStage == "" {
			r.markBytesComplete("resp_upstream")
		} else if prev, ok := r.bytes["resp_upstream"]; ok {
			prev.status = "partial"
			r.bytes["resp_upstream"] = prev
		}
	}
	return handle
}

// A nil handle selects the active response, including protocol-only streams
// which have no observed HTTP body. The caller holds r.mu.
func (r *OpsRecorder) responseLocked(handle *OpsResponse) *OpsResponse {
	if handle == nil {
		if r.activeResp == nil {
			r.activeResp = &OpsResponse{owner: r}
		}
		return r.activeResp
	}
	if handle.owner != r {
		return nil
	}
	return handle
}

// MarkResponseTerminalFrameFor preserves upstream evidence even when the
// downstream has already disconnected and byte coverage remains partial.
func (r *OpsRecorder) MarkResponseTerminalFrameFor(handle *OpsResponse) {
	if r == nil {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if !r.finalized {
		if h := r.responseLocked(handle); h != nil {
			h.terminalFrameSeen = true
		}
	}
}

// MarkResponseComplete records a protocol terminator on the active response.
func (r *OpsRecorder) MarkResponseComplete() { r.MarkResponseCompleteFor(nil) }

// MarkResponseCompleteFor records a protocol terminator for one physical response.
func (r *OpsRecorder) MarkResponseCompleteFor(handle *OpsResponse) {
	if r == nil {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.finalized {
		return
	}
	if h := r.responseLocked(handle); h != nil {
		// A scanner can report a terminal frame after a speculative read has
		// already failed. Keep protocol evidence separate from byte coverage.
		h.terminalFrameSeen = true
		if h.readErr || r.abortStage != "" {
			return
		}
		h.completed = true
		if h == r.activeResp {
			r.markBytesComplete("resp_upstream")
		}
	}
}

func (r *OpsRecorder) ResponseCompleted() bool { return r.ResponseCompletedFor(nil) }

// ResponseCompletedFor reports valid protocol completion for a physical response.
func (r *OpsRecorder) ResponseCompletedFor(handle *OpsResponse) bool {
	if r == nil {
		return false
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if handle == nil {
		handle = r.activeResp
	}
	return handle != nil && handle.owner == r && handle.completed && r.abortStage == ""
}

// MarkResponseReadError records a pre-terminal read error on the active response.
func (r *OpsRecorder) MarkResponseReadError() { r.MarkResponseReadErrorFor(nil) }

// MarkResponseReadErrorFor ignores transport teardown after a protocol terminator.
func (r *OpsRecorder) MarkResponseReadErrorFor(handle *OpsResponse) {
	if r == nil {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.finalized {
		return
	}
	if h := r.responseLocked(handle); h != nil && !h.terminalFrameSeen {
		h.readErr = true
		if prev, ok := r.bytes["resp_upstream"]; ok && h == r.activeResp {
			prev.status = "partial"
			r.bytes["resp_upstream"] = prev
		}
	}
}

// ResponseReadErr reports whether the active response had a read error.
func (r *OpsRecorder) ResponseReadErr() bool {
	if r == nil {
		return false
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.activeResp != nil && r.activeResp.readErr
}

func (r *OpsRecorder) addResponseBytes(h *OpsResponse, n int64, status string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.finalized {
		return
	}
	if h == r.activeResp && h.completed && r.abortStage == "" {
		status = "complete"
	} else if h != r.activeResp {
		// Late readers still contribute bytes, preserving the current status.
		status = "partial"
		if prev, ok := r.bytes["resp_upstream"]; ok {
			status = prev.status
		}
	}
	r.addBytes("resp_upstream", n, status)
}

func (r *OpsRecorder) completeResponseBytes(h *OpsResponse, eof bool) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.finalized {
		return
	}
	h.eofSeen = h.eofSeen || eof
	if h == r.activeResp && !h.readErr {
		r.markBytesComplete("resp_upstream")
	}
}

func (r *OpsRecorder) AddWait(d time.Duration) {
	if r == nil {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.finalized || !r.bodyMarked || r.bodyStatus != "complete" || !r.firstSend.IsZero() || d <= 0 {
		return
	}
	// Bound each addition by elapsed pre-send time, avoiding duration overflow.
	available := r.now().Sub(r.bodyAt) - r.wait
	if d > available {
		slog.Warn("ops: wait exceeds pre-send interval; clamping")
		d = available
	}
	if d > 0 {
		r.wait += d
	}
}

// StartAttempt is for application-level attempts, not physical HTTP retries.
func (r *OpsRecorder) StartAttempt(account string) *OpsAttempt {
	if r == nil {
		return nil
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.finalized {
		return nil
	}
	if len(r.attempts) == 0 {
		r.initialAccountID = r.meta.AccountID
	}
	a := &OpsAttempt{rec: r, account: r.accounts.Label(account)}
	r.attempts = append(r.attempts, a)
	return a
}

func byteStatus(status string) string {
	switch status {
	case "complete", "partial":
		return status
	default:
		return "unknown"
	}
}

func (r *OpsRecorder) AddBytes(direction string, n int64, status string) {
	if r == nil {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if !r.finalized {
		r.addBytes(direction, n, status)
	}
}

// MarkBytesComplete upgrades a direction's observation state, without adding
// bytes or changing the existing AddBytes accumulation/partial semantics.
// It can establish a known-empty observation and is ignored after Finalize.
func (r *OpsRecorder) MarkBytesComplete(direction string) {
	if r == nil {
		return
	}
	switch direction {
	case "in_wire", "req_decoded", "req_upstream", "resp_upstream", "resp_downstream":
	default:
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.finalized {
		return
	}
	r.markBytesComplete(direction)
}

func (r *OpsRecorder) markBytesComplete(direction string) {
	if r.bytes == nil {
		r.bytes = make(map[string]byteObservation)
	}
	observation := r.bytes[direction]
	observation.status = "complete"
	r.bytes[direction] = observation
}

func (r *OpsRecorder) addBytes(direction string, n int64, status string) {
	switch direction {
	case "in_wire", "req_decoded", "req_upstream", "resp_upstream", "resp_downstream":
	default:
		return
	}
	if n < 0 {
		return
	}
	if direction == "resp_upstream" && r.activeResp != nil && r.activeResp.completed && r.abortStage == "" && n == 0 && status == "partial" {
		status = "complete"
	}
	status = byteStatus(status)
	prev, seen := r.bytes[direction]
	// Incomplete observations cannot become complete through later chunks.
	if seen && prev.status != "complete" {
		status = prev.status
	}
	r.bytes[direction] = byteObservation{prev.n + n, status}
	if r.metrics.TransferBytes != nil {
		r.metrics.TransferBytes.WithLabelValues(direction).Add(float64(n))
	}
}

// MarkClientAbort accepts an already established client cancellation only.
// Each valid stage is counted once; EOF/timeouts must not call this method.
func (r *OpsRecorder) MarkClientAbort(stage string) {
	if r == nil {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.finalized || (stage != "body_read" && stage != "response") {
		return
	}
	if r.aborts == nil {
		r.aborts = make(map[string]bool)
	}
	if r.aborts[stage] {
		return
	}
	r.aborts[stage] = true
	if r.abortStage == "" || stage == "body_read" {
		r.abortStage = stage
		r.abortAt = r.now()
	}
	if r.metrics.ClientAbort != nil {
		r.metrics.ClientAbort.WithLabelValues(stage).Inc()
	}
}

// ClientAborted reports recorded client cancellation without changing state.
// A nil recorder (disabled instrumentation) has no observed cancellation.
func (r *OpsRecorder) ClientAborted() bool {
	if r == nil {
		return false
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.abortStage != ""
}

func (r *OpsRecorder) MarkSwitch() {
	if r == nil {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.finalized {
		return
	}
	r.accountSwitches++
	if r.metrics.AccountSwitches != nil {
		r.metrics.AccountSwitches.Inc()
	}
}

// MarkCooldown is called only after an account cooldown was actually written.
// Detached work without a recorder (or after the snapshot) cannot change a sample.
func (r *OpsRecorder) MarkCooldown() {
	if r != nil {
		r.cooldownTriggered.Store(true)
	}
}

// MarkFinish marks usage submission completion, including a dropped submission.
// The caller must signal submission before Finalize; Finalize never waits on it.
func (r *OpsRecorder) MarkFinish() {
	if r == nil {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if !r.finalized && r.finishAt.IsZero() {
		r.finishAt = r.now()
	}
}

// MarkFailure supplies a request-path failure with no attempt (e.g. synchronous
// billing DB failure). Async usage DB failures must never call this method.
func (r *OpsRecorder) MarkFailure(result, reason string, ev FailureEvidence) {
	if r == nil {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.finalized {
		return
	}
	r.failureResult, r.failureReason = opsResultReason(result, reason, ev)
	r.failureAt = r.now()
}

// MarkStreamFailure preserves explicit in-band stream evidence even if the
// last attempt already supplied a more specific failure reason.
func (r *OpsRecorder) MarkStreamFailure(result, reason string, ev FailureEvidence) {
	r.markFailureIfUnset(result, reason, ev, true)
}

// MarkFailureIfUnset records a request-path failure only when no earlier
// failure has been recorded, preserving higher-specificity root causes.
func (r *OpsRecorder) MarkFailureIfUnset(result, reason string, ev FailureEvidence) {
	r.markFailureIfUnset(result, reason, ev, false)
}

func (r *OpsRecorder) markFailureIfUnset(result, reason string, ev FailureEvidence, stream bool) {
	if r == nil {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.finalized {
		return
	}
	r.streamFailure = r.streamFailure || stream
	if r.failureResult != "" {
		return
	}
	if len(r.attempts) > 0 {
		last := r.attempts[len(r.attempts)-1]
		if last.done && last.result != "" && last.result != "success" && last.reason != "" && last.reason != "unknown" {
			return
		}
	}
	r.failureResult, r.failureReason = opsResultReason(result, reason, ev)
	r.failureAt = r.now()
}

func opsResultReason(result, reason string, ev FailureEvidence) (string, string) {
	result = NormalizeResult(result)
	classified := ClassifyFailure(result, ev)
	if classified != "unknown" {
		return result, classified
	}
	switch reason {
	case "upstream_rate_limit", "upstream_auth", "upstream_model_or_request", "upstream_server_error", "upstream_connect_timeout", "upstream_read_timeout", "proxy_unreachable", "client_abort_during_body_read", "client_abort_during_response", "client_abort", "gateway_panic", "gateway_db", "gateway_ratelimit", "client_bad_request", "client_auth_failed", "client_forbidden", "client_not_found", "body_too_large":
		return result, reason
	default:
		return result, "unknown"
	}
}

// OpsAttempt is a logical attempt. All its fields use rec.mu; no lock ordering
// or callback into the Recorder is required during finalization.
type OpsAttempt struct {
	rec            *OpsRecorder
	account        string
	sentAt         time.Time
	lastSentAt     time.Time
	generation     uint64
	candidate      *OpsResponse
	locked         *OpsResponse
	responseLocked bool
	done           bool
	doneAt         time.Time
	result, reason string
}

// OpsResponse identifies one physical send. Retain the handle returned by Sent
// for response callbacks that may arrive after another send has started.
// Fields are private and protected by the owning Recorder mutex.
type OpsResponse struct {
	owner                                *OpsRecorder
	bodyBound, completed, readErr        bool
	httpBody, eofSeen, terminalFrameSeen bool
	attempt                              *OpsAttempt
	generation                           uint64
	status                               int
	headersAt, firstAt, bodyAt           time.Time
	bodyErr                              error
}

func (a *OpsAttempt) update(fn func(*OpsRecorder)) {
	if a == nil || a.rec == nil {
		return
	}
	r := a.rec
	r.mu.Lock()
	defer r.mu.Unlock()
	if !r.finalized && !a.done {
		fn(r)
	}
}

// Sent returns the identity for this physical send, preserving the attempt's
// first send time. A subsequent send never replaces an already locked response.
func (a *OpsAttempt) Sent() *OpsResponse {
	var response *OpsResponse
	a.update(func(r *OpsRecorder) {
		now := r.now()
		a.lastSentAt = now
		if a.sentAt.IsZero() {
			a.sentAt = now
		}
		if r.firstSend.IsZero() {
			r.firstSend = now
		}
		a.generation++
		response = &OpsResponse{owner: r, attempt: a, generation: a.generation}
		a.candidate = response
	})
	return response
}

// updateResponse resolves the current-response convenience entry under the
// same lock as identity validation. Explicit handles remain valid after Sent.
func (a *OpsAttempt) updateResponse(response *OpsResponse, current bool, fn func(*OpsRecorder, *OpsResponse)) {
	a.update(func(r *OpsRecorder) {
		if current {
			response = a.candidate
		}
		if response == nil || response.attempt != a || (a.responseLocked && response != a.locked) {
			return
		}
		fn(r, response)
	})
}

// NoteHeaders targets the current physical response. Async callbacks should
// use the For variant with the handle returned by their own Sent call.
func (a *OpsAttempt) NoteHeaders(status int) { a.noteHeaders(nil, true, status) }
func (a *OpsAttempt) NoteHeadersFor(response *OpsResponse, status int) {
	a.noteHeaders(response, false, status)
}
func (a *OpsAttempt) noteHeaders(response *OpsResponse, current bool, status int) {
	a.updateResponse(response, current, func(r *OpsRecorder, response *OpsResponse) {
		if response.headersAt.IsZero() {
			response.headersAt = r.now()
			response.status = status
		}
	})
}

func (a *OpsAttempt) NoteFirstByte()                         { a.noteFirstByte(nil, true) }
func (a *OpsAttempt) NoteFirstByteFor(response *OpsResponse) { a.noteFirstByte(response, false) }
func (a *OpsAttempt) noteFirstByte(response *OpsResponse, current bool) {
	a.updateResponse(response, current, func(r *OpsRecorder, response *OpsResponse) {
		if !response.headersAt.IsZero() && response.firstAt.IsZero() {
			response.firstAt = r.now()
		}
	})
}

// UseResponse freezes the selected physical identity, not its future events.
func (a *OpsAttempt) UseResponse()                         { a.useResponse(nil, true) }
func (a *OpsAttempt) UseResponseFor(response *OpsResponse) { a.useResponse(response, false) }
func (a *OpsAttempt) useResponse(response *OpsResponse, current bool) {
	a.updateResponse(response, current, func(r *OpsRecorder, response *OpsResponse) {
		if !a.responseLocked && !response.headersAt.IsZero() {
			a.locked = response
			a.responseLocked = true
		}
	})
}

func (a *OpsAttempt) BodyDone(err error)                           { a.bodyDone(nil, true, err) }
func (a *OpsAttempt) BodyDoneFor(response *OpsResponse, err error) { a.bodyDone(response, false, err) }
func (a *OpsAttempt) bodyDone(response *OpsResponse, current bool, err error) {
	a.updateResponse(response, current, func(r *OpsRecorder, response *OpsResponse) {
		if response.bodyAt.IsZero() {
			response.bodyAt = r.now()
			response.bodyErr = err
		}
	})
}

func (a *OpsAttempt) Done(result, reason string, ev FailureEvidence) {
	if a == nil || a.rec == nil {
		return
	}
	r := a.rec
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.finalized || a.done {
		slog.Debug("ops: duplicate/late attempt Done ignored")
		return
	}
	a.settle(result, reason, ev, r.now(), true)
}

func (a *OpsAttempt) settle(result, reason string, ev FailureEvidence, at time.Time, observeTTFT bool) {
	a.done = true
	a.doneAt = at
	a.result, a.reason = opsResultReason(result, reason, ev)
	m := a.rec.metrics
	if m.UpstreamRequests != nil {
		m.UpstreamRequests.WithLabelValues(a.account, a.result, a.reason).Inc()
	}
	if m.ModelRequests != nil {
		m.ModelRequests.WithLabelValues(ModelClass(a.rec.meta.Model), a.result).Inc()
	}
	if observeTTFT && a.responseLocked && !a.locked.firstAt.IsZero() && !a.sentAt.IsZero() && m.UpstreamTTFT != nil {
		m.UpstreamTTFT.WithLabelValues(a.account, a.rec.endpointClass()).Observe(nonnegative(a.locked.firstAt.Sub(a.sentAt)).Seconds())
	}
}

func (a *OpsAttempt) response() OpsResponse {
	if a.responseLocked {
		return *a.locked
	}
	if a.candidate != nil {
		return *a.candidate
	}
	return OpsResponse{}
}

func nonnegative(d time.Duration) time.Duration {
	if d < 0 {
		return 0
	}
	return d
}
func boundedTime(t, lo, hi time.Time) time.Time {
	if t.IsZero() || t.Before(lo) {
		return lo
	}
	if t.After(hi) {
		return hi
	}
	return t
}

// Finalize settles all unfinished attempts, then emits exactly one request
// result/outcome and six exclusive phase samples. It never recovers a panic.
func (r *OpsRecorder) Finalize(in FinalizeInput) {
	if r == nil {
		return
	}
	var sample *OpsSample
	r.mu.Lock()
	defer func() {
		r.mu.Unlock()
		if sample != nil {
			submitOpsSample(r.sampleSink, *sample)
		}
	}()
	if r.finalized {
		slog.Debug("ops: duplicate Finalize ignored")
		return
	}
	r.finalized = true
	now := r.now()
	for _, a := range r.attempts {
		if !a.done {
			a.settle("upstream_error", "unknown", FailureEvidence{}, now, false)
		}
	}
	var last *OpsAttempt
	if len(r.attempts) > 0 {
		last = r.attempts[len(r.attempts)-1]
	}
	phases, ttft, hasTTFT := r.phases(now, last)
	var totalDuration time.Duration
	for _, d := range phases {
		totalDuration += d
	}
	m := r.metrics
	cls := r.endpointClass()
	recordPhases := r.transport != "http" || in.Status != http.StatusSwitchingProtocols
	if recordPhases {
		observePhase := func(phase string, d time.Duration) {
			if m.RequestPhase != nil {
				m.RequestPhase.WithLabelValues(phase, cls).Observe(d.Seconds())
			}
			r.windowMax.ObservePhase(phase, cls, d.Seconds())
		}
		for phase, d := range phases {
			observePhase(phase, d)
		}
		if hasTTFT {
			observePhase("headers_end", ttft)
		}
		if m.RequestPhase != nil && m.OpsRecordedRequests != nil {
			m.OpsRecordedRequests.WithLabelValues(r.transport).Inc()
		}
	}
	var firstContentToken time.Duration
	if r.firstContentTokenMarked {
		firstContentToken = nonnegative(boundedTime(r.firstContentTokenAt, r.entry, now).Sub(r.entry))
		if firstContentToken > totalDuration {
			firstContentToken = totalDuration
		}
		if m.FirstContentToken != nil {
			m.FirstContentToken.WithLabelValues(cls).Observe(firstContentToken.Seconds())
		}
		r.windowMax.ObserveFirstContentToken(cls, firstContentToken.Seconds())
	}
	if m.GatewayRequestDuration != nil {
		m.GatewayRequestDuration.WithLabelValues(cls).Observe(totalDuration.Seconds())
	}
	result, reason := r.requestResult(in, last)
	if m.GatewayRequests != nil {
		m.GatewayRequests.WithLabelValues(result, reason).Inc()
	}
	outcome := "all_failed"
	if result == "success" {
		if len(r.attempts) <= 1 {
			outcome = "first_success"
		} else {
			outcome = "retried_success"
		}
	}
	if m.Attempts != nil {
		m.Attempts.WithLabelValues(outcome).Inc()
	}
	if r.coverage != nil {
		wireComplete := r.bytes["in_wire"].status == "complete"
		complete := r.bytes["resp_downstream"].status == "complete"
		if last == nil {
			complete = complete && (!r.bodyMarked || wireComplete)
		} else {
			empty := in.BodyAbsent && !r.bodyMarked && r.abortStage == ""
			complete = complete && (wireComplete || empty) &&
				r.bytes["req_upstream"].status == "complete" && r.bytes["resp_upstream"].status == "complete"
		}
		earlyRejection := last == nil && (in.Status >= 400 || (r.failureResult != "" && r.failureResult != "success"))
		r.coverage.Complete(&r.coverageToken, CoverageSample{
			Request: recordPhases && m.RequestPhase != nil, Account: last != nil && last.account != "unknown",
			Bytes: complete, User: r.meta.UserID != 0 && r.meta.APIKeyID != 0,
			BodyBytes: (r.bodyMarked && r.bodyStatus == "complete") || (!r.bodyMarked && r.abortStage == "" && (in.BodyAbsent || earlyRejection)),
		})
	}
	if r.sampleSink != nil {
		value := r.makeSample(in, result, reason, phases, ttft, hasTTFT, firstContentToken)
		sample = &value
	}
}

func (r *OpsRecorder) requestResult(in FinalizeInput, last *OpsAttempt) (string, string) {
	if in.Panic {
		return "gateway_error", "gateway_panic"
	}
	result, reason := "", ""
	choose := func(candidateResult, candidateReason string) {
		if candidateResult != "" && (result == "" || failurePriority(candidateReason) < failurePriority(reason)) {
			result, reason = candidateResult, candidateReason
		}
	}
	if last != nil && last.result != "success" {
		choose(last.result, last.reason)
	}
	choose(r.failureResult, r.failureReason)
	if r.abortStage != "" {
		choose("client_abort", ClassifyFailure("client_abort", FailureEvidence{Stage: r.abortStage, ClientCanceled: true}))
	}
	if result != "" {
		return result, reason
	}
	if in.Status >= 400 {
		return ClassifyRejectedStatus(in.Status)
	}
	if r.bodyMarked && r.bodyStatus == "partial" {
		return "gateway_error", "unknown"
	}
	if last != nil {
		return last.result, last.reason
	}
	if in.Status == http.StatusSwitchingProtocols || (in.Status >= 200 && in.Status < 400) {
		return "success", ""
	}
	return "gateway_error", "unknown"
}

func failurePriority(reason string) int {
	order := []string{
		"upstream_rate_limit",
		"upstream_auth",
		"upstream_model_or_request",
		"upstream_server_error",
		"upstream_connect_timeout",
		"upstream_read_timeout",
		"proxy_unreachable",
		"client_abort_during_body_read",
		"client_abort_during_response",
		"client_abort",
		"gateway_panic",
		"gateway_db",
		"gateway_ratelimit",
		"client_bad_request",
		"client_auth_failed",
		"client_forbidden",
		"client_not_found",
		"body_too_large",
		"unknown",
	}
	for i, value := range order {
		if value == reason {
			return i
		}
	}
	return len(order)
}

func (r *OpsRecorder) phases(now time.Time, last *OpsAttempt) (map[string]time.Duration, time.Duration, bool) {
	p := map[string]time.Duration{"body_read": 0, "wait": 0, "gateway": 0, "upstream": 0, "response": 0, "finish": 0}
	terminal := now
	if last != nil {
		terminal = last.doneAt
		if t := last.response().bodyAt; !t.IsZero() {
			terminal = t
		}
	}
	if !r.failureAt.IsZero() {
		terminal = r.failureAt
	}
	if !r.abortAt.IsZero() {
		terminal = r.abortAt
	}
	terminal = boundedTime(terminal, r.entry, now)
	if r.firstSend.IsZero() && (r.bodyStatus == "partial" || r.abortStage == "body_read") {
		terminal = boundedTime(r.bodyAt, r.entry, now)
		if r.abortAt.After(terminal) {
			terminal = boundedTime(r.abortAt, r.entry, now)
		}
		p["body_read"] = terminal.Sub(r.entry)
		return p, 0, false
	}
	if !r.bodyMarked && r.firstSend.IsZero() {
		// Rejected without reading: no fabricated body/wait/finish observations.
		p["gateway"] = terminal.Sub(r.entry)
		return p, 0, false
	}
	body := boundedTime(r.bodyAt, r.entry, terminal)
	send := terminal
	if !r.firstSend.IsZero() {
		send = boundedTime(r.firstSend, body, terminal)
	}
	p["body_read"] = body.Sub(r.entry)
	p["wait"] = r.wait
	if p["wait"] > send.Sub(body) {
		slog.Warn("ops: wait exceeds final pre-send interval; clamping")
		p["wait"] = send.Sub(body)
	}
	p["gateway"] = send.Sub(body) - p["wait"]
	headers := terminal
	hasTTFT := false
	ttft := time.Duration(0)
	if last != nil && !r.firstSend.IsZero() {
		resp := last.response()
		if !resp.headersAt.IsZero() {
			headers = boundedTime(resp.headersAt, send, terminal)
		}
		if last.responseLocked && !last.locked.firstAt.IsZero() && !last.sentAt.IsZero() {
			hasTTFT = true
			ttft = nonnegative(last.locked.firstAt.Sub(last.sentAt))
		}
	}
	p["upstream"] = headers.Sub(send)
	p["response"] = terminal.Sub(headers)
	finish := terminal
	if !r.finishAt.IsZero() {
		finish = boundedTime(r.finishAt, terminal, now)
	}
	p["finish"] = finish.Sub(terminal)
	return p, ttft, hasTTFT
}

// RequestID is stable for the recorder lifetime when metadata has no ID.
func (r *OpsRecorder) RequestID() string {
	if r == nil {
		return ""
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.sampleRequestID()
}
func (r *OpsRecorder) sampleRequestID() string {
	if strings.TrimSpace(r.meta.RequestID) != "" {
		return r.meta.RequestID
	}
	return r.internalRequestID
}
func samplePtr[T any](value T) *T { return &value }
func optionalSampleID(value int64) *int64 {
	if value == 0 {
		return nil
	}
	return &value
}
func optionalSampleText(value string) *string {
	if value == "" {
		return nil
	}
	return &value
}
func sampleMilliseconds(duration time.Duration) *int {
	value := nonnegative(duration).Milliseconds()
	// SQL phase columns are INT. Saturate observations beyond ~24.8 days rather
	// than overflowing into negative values or dropping the whole async batch.
	if value > 1<<31-1 {
		value = 1<<31 - 1
	}
	return samplePtr(int(value))
}

func (r *OpsRecorder) projectionMeta(result, reason string) *OpsProjectionMeta {
	m := &OpsProjectionMeta{
		InitialAccountID:  r.initialAccountID,
		Node:              opsClusterNode,
		Protocol:          r.transport,
		AccountSwitches:   r.accountSwitches,
		CooldownTriggered: r.cooldownTriggered.Load(),
		Terminal:          "unknown",
		BodyMissing:       !r.bodyMarked,
		SendMissing:       r.firstSend.IsZero(),
		HeadersMissing:    true,
		FinishMissing:     r.finishAt.IsZero(),
	}
	resp := r.activeResp
	if n := len(r.attempts); n > 0 {
		last := r.attempts[n-1]
		m.HeadersMissing = last.response().headersAt.IsZero()
		// Never carry a previous retry's terminator into the final attempt.
		if last.responseLocked {
			resp = last.locked
		} else if resp != nil && resp.attempt != nil && resp != last.candidate {
			resp = nil
		}
	}
	if resp != nil {
		m.StreamTerminalFrameSeen = samplePtr(resp.terminalFrameSeen)
		if resp.httpBody {
			m.StreamEOFSeen = samplePtr(resp.eofSeen)
		}
	}
	switch {
	case reason == "upstream_read_timeout":
		m.Terminal = reason
	case reason == "client_abort_during_response" || r.abortStage == "response":
		m.Terminal = "client_abort_during_response"
	case r.streamFailure:
		m.Terminal = "stream_error"
	case result == "success" || result == "ok":
		if resp != nil && resp.terminalFrameSeen && r.abortStage == "" {
			m.Terminal = "completed"
		}
	case resp != nil && (resp.readErr || resp.terminalFrameSeen):
		m.Terminal = "stream_error"
	}
	return m
}

func (r *OpsRecorder) makeSample(in FinalizeInput, result, reason string, phases map[string]time.Duration, ttft time.Duration, hasTTFT bool, firstContentToken time.Duration) OpsSample {
	endpoint := r.endpoint()
	class := r.endpointClass()
	failed := 0
	for _, attempt := range r.attempts {
		if attempt.result != "success" {
			failed++
		}
	}
	total := time.Duration(0)
	for _, duration := range phases {
		total += duration
	}
	sample := OpsSample{
		Projection: r.projectionMeta(result, reason),
		ObservedAt: r.entry, RequestID: r.sampleRequestID(),
		ClientRequestID: optionalSampleText(strings.TrimSpace(r.meta.ClientRequestID)),
		UserID:          optionalSampleID(r.meta.UserID), UserEmail: optionalSampleText(r.meta.UserEmail),
		APIKeyID: optionalSampleID(r.meta.APIKeyID), APIKeyName: optionalSampleText(r.meta.APIKeyName), APIKeyMasked: optionalSampleText(r.meta.APIKeyMasked),
		AccountID: optionalSampleID(r.meta.AccountID), AccountName: optionalSampleText(r.meta.AccountName),
		GroupID: optionalSampleID(r.meta.GroupID), GroupName: optionalSampleText(r.meta.GroupName),
		Platform: optionalSampleText(r.meta.Platform), Model: optionalSampleText(r.meta.Model), Endpoint: samplePtr(endpoint), EndpointClass: samplePtr(class), HTTPMethod: optionalSampleText(r.httpMethod),
		Result: samplePtr(result), HTTPStatus: samplePtr(in.Status), FailureReason: samplePtr(reason), AttemptCount: samplePtr(len(r.attempts)), FailedAttempts: samplePtr(failed), Node: samplePtr(opsSampleNode),
		BodyReadMs: sampleMilliseconds(phases["body_read"]), GatewayMs: sampleMilliseconds(phases["gateway"]), WaitMs: sampleMilliseconds(phases["wait"]), UpstreamMs: sampleMilliseconds(phases["upstream"]), ResponseMs: sampleMilliseconds(phases["response"]), FinishMs: sampleMilliseconds(phases["finish"]), TotalMs: sampleMilliseconds(total),
	}
	if result != "success" {
		sample.ErrorMessage = optionalSampleText(r.errorMessage)
		if r.upstreamStatus > 0 {
			sample.UpstreamStatus = samplePtr(r.upstreamStatus)
		}
		sample.UpstreamErrorCode = optionalSampleText(r.upstreamErrorCode)
	}
	if r.firstContentTokenMarked {
		sample.FirstContentTokenMs = sampleMilliseconds(firstContentToken)
	}
	if hasTTFT {
		sample.HeadersEndMs = sampleMilliseconds(ttft)
	}
	if r.bodyMarked && r.declared >= 0 {
		sample.BytesInDeclared = samplePtr(r.declared)
	}
	bytes := func(direction, source string) (*int64, *string, *string) {
		observation, seen := r.bytes[direction]
		if !seen {
			return nil, samplePtr("unknown"), samplePtr("unknown")
		}
		return samplePtr(observation.n), samplePtr(byteStatus(observation.status)), samplePtr(source)
	}
	sample.BytesInWire, sample.BytesInWireStatus, sample.BytesInWireSource = bytes("in_wire", "body_read")
	sample.BytesUpReqTotal, sample.BytesUpReqTotalStatus, sample.BytesUpReqTotalSource = bytes("req_upstream", "request_body_read")
	sample.BytesRespUpstream, sample.BytesRespUpstreamStatus, sample.BytesRespUpstreamSource = bytes("resp_upstream", "response_body_read")
	sample.BytesRespDownstream, sample.BytesRespDownstreamStatus, sample.BytesRespDownstreamSource = bytes("resp_downstream", "writer_size")
	if decoded, seen := r.bytes["req_decoded"]; seen {
		sample.BytesInDecoded = samplePtr(decoded.n)
	}
	return sample
}

// Only the sink call is isolated; business panics remain Recovery's concern.
// Queue rejection is owned/logged by the writer and cannot affect metrics.
func submitOpsSample(sink OpsSampleSink, sample OpsSample) {
	if sink == nil {
		return
	}
	defer func() {
		if recovered := recover(); recovered != nil {
			slog.Warn("ops sample sink panic", "panic", recovered)
		}
	}()
	sink.Submit(sample)
}

// UsageLogFields freezes optional usage observations at the caller's instant.
// It must run on the request goroutine before usage submission. The returned
// scalars are independent of Recorder and safe for an asynchronous worker.
// Latency is a pre-submit lower bound: gateway + wait + elapsed since observed
// t_done. It intentionally excludes the future Submit/fallback duration, without
// changing MarkFinish, phase metrics or the final request sample.
func (r *OpsRecorder) UsageLogFields() (bodyBytes, gatewayLatencyMs *int64) {
	if r == nil {
		return nil, nil
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if body, seen := r.bytes["in_wire"]; seen {
		bodyBytes = samplePtr(body.n)
	}
	if len(r.attempts) == 0 || r.firstSend.IsZero() {
		return bodyBytes, nil
	}
	last := r.attempts[len(r.attempts)-1]
	terminal := last.doneAt
	if bodyAt := last.response().bodyAt; !bodyAt.IsZero() {
		terminal = bodyAt
	}
	if !r.failureAt.IsZero() {
		terminal = r.failureAt
	}
	if !r.abortAt.IsZero() {
		terminal = r.abortAt
	}
	if terminal.IsZero() {
		return bodyBytes, nil
	} // Never invent a response terminal.
	now := r.now()
	terminal = boundedTime(terminal, r.entry, now)
	phases, _, _ := r.phases(now, last)
	latency := nonnegative(phases["gateway"] + phases["wait"] + nonnegative(now.Sub(terminal))).Milliseconds()
	return bodyBytes, &latency
}
