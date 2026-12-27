package service

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/netip"
	"regexp"
	"strconv"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/monitoring"
)

const (
	OpsProjectionMaxBytes   = 16 * 1024
	maxProjectionCandidates = 64
	maxProjectionRows       = 10000
)

var (
	projectionResource       = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$`)
	projectionSecret         = regexp.MustCompile(`sk-[a-z0-9-]{8,}`)
	projectionSlot           = regexp.MustCompile(`^Acct#[0-9a-f]{8}$`)
	errProjectionUnavailable = errors.New("ops projection unavailable")
	projectionID             = regexp.MustCompile(`^[A-Za-z0-9_.:-]{1,128}$`)

	// Match the client's Selector redaction guard in addition to its ID alphabet.
	sensitiveProjectionID = regexp.MustCompile(`(?i)sk-[a-z0-9._-]{8,}|(?:^|[^a-z0-9_-])(?:pass(?:word|wd)|token|secret|api[_-]?key|authorization|access[_-]?token|refresh[_-]?token):.|(?:^|[^0-9])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?:[^0-9]|$)`)
	projectionIPPart      = regexp.MustCompile(`(?i)[0-9a-f:]+`)
)

// ValidOpsProjectionID uses the same boundary for selectors and exported correlation IDs.
func ValidOpsProjectionID(value string) bool {
	if !projectionID.MatchString(value) || value == "." || value == ".." || sensitiveProjectionID.MatchString(value) {
		return false
	}
	for _, part := range projectionIPPart.FindAllString(value, -1) {
		if ip, err := netip.ParseAddr(part); err == nil && ip.Is6() {
			return false
		}
	}
	return true
}

// The ring uses a private envelope. Neither raw initial IDs nor projection
// metadata become fields of the existing admin response.
type opsRingSample struct {
	monitoring.OpsSample
	Meta        *monitoring.OpsProjectionMeta `json:"projection_meta,omitempty"`
	InitialSlot *string                       `json:"initial_slot,omitempty"`
	FinalSlot   *string                       `json:"final_slot,omitempty"`
}

func accountSlot(salt string, id int64) *string {
	if id <= 0 || len(salt) < 16 {
		return nil
	}
	mac := hmac.New(sha256.New, []byte(salt))
	mac.Write([]byte(strconv.FormatInt(id, 10)))
	slot := "Acct#" + hex.EncodeToString(mac.Sum(nil)[:4])
	return &slot
}

func (w *OpsSampleWriter) ringSample(s monitoring.OpsSample) opsRingSample {
	row := opsRingSample{OpsSample: s}
	if !w.projectionEnabled || s.Projection == nil {
		return row
	}
	meta := *s.Projection
	meta.Node = projectionName(meta.Node)
	row.Meta = &meta
	// Compute both slots under the same salt, including during a rolling
	// rotation. A retry that stayed on one account needs only one HMAC.
	row.InitialSlot = accountSlot(w.projectionSalt, meta.InitialAccountID)
	if s.AccountID != nil {
		if *s.AccountID == meta.InitialAccountID {
			row.FinalSlot = row.InitialSlot
		} else {
			row.FinalSlot = accountSlot(w.projectionSalt, *s.AccountID)
		}
	}
	return row
}

// OpsProjectionReader adds read-only SQL enrichment to a ring snapshot.
type OpsProjectionReader struct {
	writer *OpsSampleWriter
	db     *sql.DB
}

func NewOpsProjectionReader(writer *OpsSampleWriter, db *sql.DB) *OpsProjectionReader {
	return &OpsProjectionReader{writer: writer, db: db}
}

// Only the following allowlisted DTOs may reach the internal HTTP endpoint.
type OpsProjectionResponse struct {
	SchemaVersion      string                `json:"schema_version"`
	MatchStatus        string                `json:"match_status"`
	SampleSourceStatus string                `json:"sample_source_status"`
	ObservedAt         time.Time             `json:"observed_at"`
	Projection         *requestProjection    `json:"projection"`
	Candidates         []projectionCandidate `json:"candidates"`
}

type projectionCandidate struct {
	Time       time.Time `json:"time"`
	Pod        string    `json:"pod"`
	KeyRef     *string   `json:"key_ref"`
	HTTPStatus *int      `json:"http_status"`
}

type projectionDetails struct {
	Result                  string                 `json:"result"`
	StreamTerminalFrameSeen *bool                  `json:"stream_terminal_frame_seen"`
	StreamOutcome           string                 `json:"stream_outcome"`
	FailureCode             *string                `json:"failure_code"`
	PromptCache             *projectionPromptCache `json:"prompt_cache"`
	Timing                  struct {
		HeadersEndMs *int64 `json:"headers_end_ms"`
		TotalMs      *int   `json:"total_ms"`
	} `json:"timing_ms"`
	EndpointClass string  `json:"endpoint_class"`
	Protocol      *string `json:"protocol"`
	Phases        struct {
		BodyRead *int `json:"body_read"`
		Wait     *int `json:"wait"`
		Gateway  *int `json:"gateway"`
		Upstream *int `json:"upstream"`
		Response *int `json:"response"`
		Finish   *int `json:"finish"`
	} `json:"phases_ms"`
	TTFT struct {
		UpstreamFirstByte *int `json:"upstream_first_byte"`
		FirstContentToken *int `json:"first_content_token"`
	} `json:"ttft_ms"`
	Bytes struct {
		RequestBytes  *int64 `json:"request_bytes"`
		ResponseBytes *int64 `json:"response_bytes"`
		StreamEOFSeen *bool  `json:"stream_eof_seen"`
	} `json:"bytes"`
}

type requestProjection struct {
	Pod  string `json:"pod"`
	Node string `json:"node"`
	projectionDetails
	HTTPStatus           int     `json:"http_status"`
	StreamTerminalStatus string  `json:"stream_terminal_status"`
	FailureReasonCode    *string `json:"failure_reason_code"`
	AccountPool          struct {
		Attempts          int     `json:"attempts"`
		AccountSwitches   int     `json:"account_switches"`
		InitialSlot       *string `json:"initial_slot_anon"`
		FinalSlot         *string `json:"final_slot_anon"`
		CooldownTriggered bool    `json:"cooldown_triggered"`
	} `json:"account_pool"`
	EdgeTerminationCode *string `json:"edge_termination_code"`
}

func projectionName(name string) string {
	if !projectionResource.MatchString(name) || projectionSecret.MatchString(name) {
		return "unknown"
	}
	return name
}

func projectionFailure(reason string) *string {
	switch reason {
	case "upstream_server_error":
		reason = "upstream_5xx"
	case "upstream_read_timeout", "client_abort_during_response", "stream_error",
		"upstream_5xx", "upstream_429", "gateway_timeout", "queue_timeout", "unknown":
	default:
		return nil
	}
	return &reason
}

func observedCount[T ~int | ~int64](n *T) *T {
	if n != nil && *n >= 0 {
		return n
	}
	return nil
}

func (s opsRingSample) pod() string {
	if s.Node == nil {
		return "unknown"
	}
	return projectionName(*s.Node)
}

func projectionRef(prefix string, id *int64) *string {
	if id == nil || *id <= 0 {
		return nil
	}
	return new(prefix + strconv.FormatInt(*id, 10))
}

func (s opsRingSample) httpStatus() *int {
	if s.HTTPStatus == nil || *s.HTTPStatus < 100 || *s.HTTPStatus > 599 {
		return nil
	}
	return s.HTTPStatus
}

func (s opsRingSample) candidate() projectionCandidate {
	return projectionCandidate{Time: s.ObservedAt.UTC(), Pod: s.pod(), KeyRef: projectionRef("K", s.APIKeyID), HTTPStatus: s.httpStatus()}
}

func (s opsRingSample) details() projectionDetails {
	p := projectionDetails{EndpointClass: "other"}
	if s.EndpointClass != nil && (*s.EndpointClass == "responses" || *s.EndpointClass == "chat") {
		p.EndpointClass = *s.EndpointClass
	}
	if s.Meta != nil {
		switch s.Meta.Protocol {
		case "http", "https", "ws", "wss", "websocket", "sse":
			p.Protocol = &s.Meta.Protocol
		}
		p.StreamTerminalFrameSeen = s.Meta.StreamTerminalFrameSeen
		p.Bytes.StreamEOFSeen = s.Meta.StreamEOFSeen
	}
	s.projectOutcome(&p)
	p.Timing.TotalMs = observedCount(s.TotalMs)
	if n := observedCount(s.HeadersEndMs); n != nil {
		p.Timing.HeadersEndMs = new(int64(*n))
	}
	p.Phases.BodyRead = observedCount(s.BodyReadMs)
	p.Phases.Wait = observedCount(s.WaitMs)
	p.Phases.Gateway = observedCount(s.GatewayMs)
	p.Phases.Upstream = observedCount(s.UpstreamMs)
	p.Phases.Response = observedCount(s.ResponseMs)
	p.Phases.Finish = observedCount(s.FinishMs)
	// OpsRecorder stores firstAt - sentAt here, outside the six exclusive phases.
	p.TTFT.UpstreamFirstByte = observedCount(s.HeadersEndMs)
	p.TTFT.FirstContentToken = observedCount(s.FirstContentTokenMs)
	p.Bytes.RequestBytes = observedCount(s.BytesInWire)
	p.Bytes.ResponseBytes = observedCount(s.BytesRespDownstream)
	if s.Meta != nil {
		if s.Meta.BodyMissing {
			p.Phases.BodyRead, p.Phases.Wait = nil, nil
		}
		if s.Meta.SendMissing {
			p.Phases.Upstream = nil
		}
		if s.Meta.HeadersMissing {
			p.Phases.Response = nil
		}
		if s.Meta.FinishMissing {
			p.Phases.Finish = nil
		}
	}
	return p
}

func (s opsRingSample) projectOutcome(p *projectionDetails) {
	p.Result, p.StreamOutcome = "unknown", "unknown"
	if s.Result != nil {
		switch *s.Result {
		case "success", "ok":
			p.Result = "success"
		case "client_abort", "aborted":
			p.Result = "aborted"
		case "failed", "failure", "upstream_error", "timeout", "gateway_error", "rejected":
			p.Result = "failed"
		}
	}
	if s.Meta != nil {
		switch s.Meta.Terminal {
		case "completed", "upstream_read_timeout", "client_abort_during_response", "stream_error":
			p.StreamOutcome = s.Meta.Terminal
		}
	}
	reason := ""
	if s.FailureReason != nil {
		reason = *s.FailureReason
		p.FailureCode = projectionFailure(reason)
		if reason == "upstream_rate_limit" && s.UpstreamStatus != nil && *s.UpstreamStatus == 429 {
			p.FailureCode = new("upstream_429")
		}
	}
	// Older ring entries conflate a teardown read error with a business
	// failure. Only explicit failure evidence overrides a successful result.
	switch {
	case reason == "upstream_read_timeout" || p.StreamOutcome == "upstream_read_timeout":
		p.StreamOutcome = "upstream_read_timeout"
	case reason == "client_abort_during_response" || p.StreamOutcome == "client_abort_during_response":
		p.StreamOutcome = "client_abort_during_response"
	case reason == "stream_error":
		p.StreamOutcome = "stream_error"
	case p.Result == "success":
		if p.StreamTerminalFrameSeen != nil && *p.StreamTerminalFrameSeen {
			p.StreamOutcome = "completed"
		} else if p.StreamOutcome == "stream_error" || p.StreamTerminalFrameSeen != nil {
			p.StreamOutcome = "unknown"
		}
		p.FailureCode = nil
		return
	case p.Result == "aborted" && reason != "client_abort_during_body_read":
		p.StreamOutcome = "client_abort_during_response"
	case p.Result == "failed" && (p.StreamOutcome == "completed" || (p.StreamTerminalFrameSeen != nil && *p.StreamTerminalFrameSeen)):
		p.StreamOutcome = "stream_error"
	}
	switch p.StreamOutcome {
	case "upstream_read_timeout", "client_abort_during_response", "stream_error":
		if p.StreamOutcome != "stream_error" || p.FailureCode == nil || *p.FailureCode == "unknown" {
			p.FailureCode = new(p.StreamOutcome)
		}
	}
}

func (s opsRingSample) slots(salt string) (initial, final *string) {
	if len(salt) < 16 {
		return nil, nil
	}
	if s.InitialSlot != nil && projectionSlot.MatchString(*s.InitialSlot) {
		initial = s.InitialSlot
	}
	if s.FinalSlot != nil && projectionSlot.MatchString(*s.FinalSlot) {
		final = s.FinalSlot
	}
	return initial, final
}

func (s opsRingSample) project(c projectionCandidate, salt string) *requestProjection {
	d := s.details()
	if s.Meta == nil {
		// Preserve the original HTTP default for legacy v1 snapshots.
		d.Protocol = new("http")
	}
	if c.HTTPStatus == nil || d.EndpointClass == "other" || d.Protocol == nil {
		return nil
	}
	p := &requestProjection{projectionDetails: d, Pod: c.Pod, Node: "unknown", HTTPStatus: *c.HTTPStatus,
		StreamTerminalStatus: d.StreamOutcome, FailureReasonCode: d.FailureCode}
	if s.Meta != nil {
		p.Node = projectionName(s.Meta.Node)
		p.AccountPool.AccountSwitches = max(0, s.Meta.AccountSwitches)
		p.AccountPool.CooldownTriggered = s.Meta.CooldownTriggered
		p.AccountPool.InitialSlot, p.AccountPool.FinalSlot = s.slots(salt)
	}
	if s.AttemptCount != nil {
		p.AccountPool.Attempts = max(0, *s.AttemptCount)
	}
	return p
}

func (w *OpsSampleWriter) RequestProjection(ctx context.Context, kind, value string, minutes int) (*OpsProjectionResponse, error) {
	return NewOpsProjectionReader(w, nil).RequestProjection(ctx, kind, value, minutes)
}

// RequestProjection scans a single bounded LRANGE snapshot. The admin query's
// fuzzy match and result limit could hide a reused ID. Never stop at one hit.
func (r *OpsProjectionReader) RequestProjection(ctx context.Context, kind, value string, minutes int) (*OpsProjectionResponse, error) {
	w := r.writer
	now := time.Now().UTC()
	out := &OpsProjectionResponse{SchemaVersion: "1.0", ObservedAt: now, SampleSourceStatus: "ok",
		MatchStatus: "not_found", Candidates: []projectionCandidate{}}
	if w == nil {
		out.SampleSourceStatus = "disabled"
		return out, nil
	}
	if w.store == nil || w.maxItems > maxProjectionRows {
		return nil, errProjectionUnavailable
	}
	rows, err := w.store.List(ctx, w.maxItems)
	if err != nil {
		return nil, errProjectionUnavailable
	}
	start := now.Add(-time.Duration(minutes) * time.Minute)
	covered := false
	var first opsRingSample
	for _, raw := range rows {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		var s opsRingSample
		if json.Unmarshal([]byte(raw), &s) != nil || s.ObservedAt.IsZero() || s.RequestID == "" {
			out.SampleSourceStatus = "partial"
			continue
		}
		if s.ObservedAt.Before(start) {
			covered = true
			continue
		}
		if s.ObservedAt.After(now) {
			continue
		}
		if !(kind == "request_id" && s.RequestID == value ||
			kind == "client_request_id" && s.ClientRequestID != nil && *s.ClientRequestID == value) {
			continue
		}
		if len(out.Candidates) == maxProjectionCandidates {
			out.SampleSourceStatus = "partial"
			continue
		}
		if len(out.Candidates) == 0 {
			first = s
		}
		out.Candidates = append(out.Candidates, s.candidate())
	}
	if len(rows) == w.maxItems && !covered && out.SampleSourceStatus == "ok" {
		out.SampleSourceStatus = "ring_evicted"
	}
	switch len(out.Candidates) {
	case 0:
	case 1:
		out.Projection = first.project(out.Candidates[0], w.projectionSalt)
		if out.Projection == nil {
			// Cannot represent other endpoint classes or invalid statuses in v1.
			return nil, errProjectionUnavailable
		}
		if (out.Projection.Pod == "unknown" || out.Projection.Node == "unknown") && out.SampleSourceStatus == "ok" {
			out.SampleSourceStatus = "partial"
		}
		out.Projection.PromptCache = r.promptCaches(ctx, []opsRingSample{first})[0]
		out.MatchStatus = "unique_match"
		out.Candidates = []projectionCandidate{}
	default:
		out.MatchStatus = "ambiguous_candidates"
	}
	return out, nil
}
