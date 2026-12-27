package service

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"regexp"
	"strconv"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/monitoring"
)

const (
	maxProjectionCandidates = 64 // < 12 KiB even with full-length resource names and int64 key IDs
	maxProjectionRows       = 10000
)

var (
	projectionResource       = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$`)
	projectionSecret         = regexp.MustCompile(`sk-[a-z0-9-]{8,}`)
	projectionSlot           = regexp.MustCompile(`^Acct#[0-9a-f]{8}$`)
	errProjectionUnavailable = errors.New("ops projection unavailable")
)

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

type requestProjection struct {
	Pod                  string  `json:"pod"`
	Node                 string  `json:"node"`
	EndpointClass        string  `json:"endpoint_class"`
	Protocol             string  `json:"protocol"`
	HTTPStatus           int     `json:"http_status"`
	StreamTerminalStatus string  `json:"stream_terminal_status"`
	FailureReasonCode    *string `json:"failure_reason_code"`
	Phases               struct {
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
	AccountPool struct {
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

func (s opsRingSample) candidate() projectionCandidate {
	c := projectionCandidate{Time: s.ObservedAt.UTC(), Pod: "unknown"}
	if s.Node != nil {
		c.Pod = projectionName(*s.Node)
	}
	if s.APIKeyID != nil && *s.APIKeyID > 0 {
		ref := "K" + strconv.FormatInt(*s.APIKeyID, 10)
		c.KeyRef = &ref
	}
	if s.HTTPStatus != nil && *s.HTTPStatus >= 100 && *s.HTTPStatus <= 599 {
		c.HTTPStatus = s.HTTPStatus
	}
	return c
}

func (s opsRingSample) project(c projectionCandidate, salt string) *requestProjection {
	if c.HTTPStatus == nil || s.EndpointClass == nil || (*s.EndpointClass != "responses" && *s.EndpointClass != "chat") {
		return nil
	}
	p := &requestProjection{Pod: c.Pod, Node: "unknown", HTTPStatus: *c.HTTPStatus,
		EndpointClass: *s.EndpointClass, Protocol: "http", StreamTerminalStatus: "unknown"}
	if s.Meta != nil {
		switch s.Meta.Protocol {
		case "http", "https", "ws", "wss", "websocket", "sse":
			p.Protocol = s.Meta.Protocol
		default:
			return nil
		}
		p.Node = projectionName(s.Meta.Node)
		switch s.Meta.Terminal {
		case "completed", "client_abort_during_response", "upstream_read_timeout", "stream_error":
			p.StreamTerminalStatus = s.Meta.Terminal
		}
		p.Bytes.StreamEOFSeen = s.Meta.StreamEOFSeen
		p.AccountPool.AccountSwitches = max(0, s.Meta.AccountSwitches)
		p.AccountPool.CooldownTriggered = s.Meta.CooldownTriggered
		if len(salt) >= 16 {
			if s.InitialSlot != nil && projectionSlot.MatchString(*s.InitialSlot) {
				p.AccountPool.InitialSlot = s.InitialSlot
			}
			if s.FinalSlot != nil && projectionSlot.MatchString(*s.FinalSlot) {
				p.AccountPool.FinalSlot = s.FinalSlot
			}
		}
	}
	if s.FailureReason != nil {
		p.FailureReasonCode = projectionFailure(*s.FailureReason)
		// Upstream rate limits can also be HTTP 529 or in-band errors.
		if *s.FailureReason == "upstream_rate_limit" && s.UpstreamStatus != nil && *s.UpstreamStatus == 429 {
			p.FailureReasonCode = projectionFailure("upstream_429")
		}
		switch *s.FailureReason {
		case "client_abort_during_response", "upstream_read_timeout", "stream_error":
			p.StreamTerminalStatus = *s.FailureReason
		}
	}
	if p.FailureReasonCode == nil || *p.FailureReasonCode == "unknown" {
		if p.StreamTerminalStatus != "unknown" {
			p.FailureReasonCode = projectionFailure(p.StreamTerminalStatus)
		}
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
	if s.AttemptCount != nil {
		p.AccountPool.Attempts = max(0, *s.AttemptCount)
	}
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

// RequestProjection scans a single bounded LRANGE snapshot. The admin query's
// fuzzy match and result limit could hide a reused ID. Never stop at one hit.
func (w *OpsSampleWriter) RequestProjection(ctx context.Context, kind, value string, minutes int) (*OpsProjectionResponse, error) {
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
		out.MatchStatus = "unique_match"
		out.Candidates = []projectionCandidate{}
	default:
		out.MatchStatus = "ambiguous_candidates"
	}
	return out, nil
}
