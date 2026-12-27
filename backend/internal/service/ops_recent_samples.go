package service

import (
	"context"
	"encoding/json"
	"fmt"
	"math"
	"regexp"
	"sort"
	"strings"
	"time"
)

type OpsRecentSamples struct {
	SchemaVersion string             `json:"schema_version"`
	GeneratedAt   time.Time          `json:"generated_at"`
	WindowMinutes int                `json:"window_minutes"`
	TotalInRing   int                `json:"total_in_ring"`
	Items         []recentSampleItem `json:"items"`
}

// recentSampleItem carries the correlation fields used by the local facts
// collector. Ambiguous request-projection matches must remain four fields.
type recentSampleItem struct {
	projectionDetails
	RequestID       string    `json:"request_id"`
	ClientRequestID *string   `json:"client_request_id"`
	Model           *string   `json:"model"`
	AccountSlotAnon *string   `json:"account_slot_anon"`
	AccountSwitches int       `json:"account_switches"`
	UserRef         *string   `json:"user_ref"`
	KeyRef          *string   `json:"key_ref"`
	Time            time.Time `json:"time"`
	Pod             string    `json:"pod"`
	HTTPStatus      *int      `json:"http_status"`
}

var sampleModel = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}$`)

func safeSampleID(id string) bool {
	return ValidOpsProjectionID(id) && !strings.Contains(strings.ToLower(id), "sk-")
}

func (s opsRingSample) recentItem(salt string) recentSampleItem {
	item := recentSampleItem{
		projectionDetails: s.details(), RequestID: s.RequestID,
		Time: s.ObservedAt.UTC(), Pod: s.pod(), HTTPStatus: s.httpStatus(),
		UserRef: projectionRef("U", s.UserID), KeyRef: projectionRef("K", s.APIKeyID),
	}
	if id := s.ClientRequestID; id != nil && safeSampleID(*id) {
		item.ClientRequestID = id
	}
	if m := s.Model; m != nil && sampleModel.MatchString(*m) && !strings.Contains(strings.ToLower(*m), "sk-") && !sensitiveProjectionID.MatchString(*m) {
		item.Model = m
	}
	if s.Meta != nil {
		item.AccountSwitches = max(0, s.Meta.AccountSwitches)
	}
	initial, final := s.slots(salt)
	item.AccountSlotAnon = final
	if final == nil {
		item.AccountSlotAnon = initial
	}
	return item
}

type projectionPromptCache struct {
	InputTokens         int64   `json:"input_tokens"`
	CacheReadTokens     int64   `json:"cache_read_tokens"`
	CacheCreationTokens int64   `json:"cache_creation_tokens"`
	CacheHitRatio       float64 `json:"cache_hit_ratio"`
	Status              string  `json:"status"`
}

func (p *projectionPromptCache) classify() {
	switch {
	case p.CacheReadTokens > 0:
		p.Status = "hit"
		total := float64(p.InputTokens) + float64(p.CacheReadTokens) + float64(p.CacheCreationTokens)
		p.CacheHitRatio = math.Round(float64(p.CacheReadTokens)/total*10000) / 10000
	case p.CacheCreationTokens > 0:
		p.Status = "creation_only"
	case p.InputTokens > 0:
		p.Status = "miss"
	default:
		p.Status = "not_applicable"
	}
}

type projectionUsageKey struct {
	apiKeyID  int64
	requestID string
}

// Match resolveUsageBillingRequestID's client/local priority for SQL only.
func (s opsRingSample) usageKey() (projectionUsageKey, bool) {
	if s.APIKeyID == nil || *s.APIKeyID <= 0 {
		return projectionUsageKey{}, false
	}
	if s.ClientRequestID != nil {
		if id := strings.TrimSpace(*s.ClientRequestID); id != "" {
			return projectionUsageKey{*s.APIKeyID, "client:" + id}, true
		}
	}
	id := strings.TrimSpace(s.RequestID)
	return projectionUsageKey{*s.APIKeyID, "local:" + id}, id != ""
}

// An absent/delayed usage row or a failed query must never suppress a sample.
// Publish only after the entire batch succeeds, including rows.Err().
func (r *OpsProjectionReader) promptCaches(ctx context.Context, samples []opsRingSample) map[int]*projectionPromptCache {
	if r.db == nil || len(samples) == 0 {
		return nil
	}
	index := make(map[projectionUsageKey][]int)
	var pairs []string
	var args []any
	for i, s := range samples {
		k, ok := s.usageKey()
		if !ok {
			continue
		}
		if len(index[k]) == 0 {
			pairs = append(pairs, fmt.Sprintf("($%d,$%d)", len(args)+1, len(args)+2))
			args = append(args, k.apiKeyID, k.requestID)
		}
		index[k] = append(index[k], i)
	}
	if len(args) == 0 {
		return nil
	}
	timeout := 400 * time.Millisecond
	if deadline, ok := ctx.Deadline(); ok {
		timeout = min(timeout, time.Until(deadline)/2)
	}
	if timeout <= 0 {
		return nil
	}
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	rows, err := r.db.QueryContext(ctx, `SELECT api_key_id, request_id, user_id, input_tokens, cache_read_tokens, cache_creation_tokens
	FROM usage_logs WHERE (api_key_id, request_id) IN (`+strings.Join(pairs, ",")+")", args...)
	if err != nil {
		return nil
	}
	defer rows.Close()
	caches := make(map[int]*projectionPromptCache, len(samples))
	for rows.Next() {
		var k projectionUsageKey
		var uid int64
		var p projectionPromptCache
		if rows.Scan(&k.apiKeyID, &k.requestID, &uid, &p.InputTokens, &p.CacheReadTokens, &p.CacheCreationTokens) != nil {
			return nil
		}
		if p.InputTokens < 0 || p.CacheReadTokens < 0 || p.CacheCreationTokens < 0 {
			continue
		}
		p.classify()
		for _, i := range index[k] {
			if user := samples[i].UserID; user == nil || *user == uid {
				caches[i] = &p
			}
		}
	}
	if rows.Err() != nil || ctx.Err() != nil {
		return nil
	}
	return caches
}

func (r *OpsProjectionReader) RecentSamples(ctx context.Context, minutes, limit int) (*OpsRecentSamples, error) {
	w := r.writer
	if w == nil || w.store == nil || w.maxItems > maxProjectionRows || minutes < 1 || minutes > 1440 || limit < 1 || limit > 500 {
		return nil, errProjectionUnavailable
	}
	now := time.Now().UTC()
	rows, err := w.store.List(ctx, w.maxItems)
	if err != nil {
		return nil, errProjectionUnavailable
	}
	out := &OpsRecentSamples{SchemaVersion: "1.1", GeneratedAt: now, WindowMinutes: minutes, TotalInRing: len(rows), Items: []recentSampleItem{}}
	start := now.Add(-time.Duration(minutes) * time.Minute)
	// Redis batches may arrive out of order. Retain the newest observation
	// per (pod, request ID), matching the facts collector and K8s log index.
	type requestKey struct {
		pod string
		id  string
	}
	seen := make(map[requestKey]int)
	var samples []opsRingSample
	for _, raw := range rows {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		var s opsRingSample
		if json.Unmarshal([]byte(raw), &s) != nil || s.ObservedAt.Before(start) || s.ObservedAt.After(now) || !safeSampleID(s.RequestID) {
			continue
		}
		k := requestKey{pod: s.pod(), id: s.RequestID}
		if i, ok := seen[k]; ok {
			if samples[i].ObservedAt.Before(s.ObservedAt) {
				samples[i] = s
			}
			continue
		}
		seen[k] = len(samples)
		samples = append(samples, s)
	}
	sort.SliceStable(samples, func(i, j int) bool { return samples[i].ObservedAt.After(samples[j].ObservedAt) })
	samples = samples[:min(len(samples), limit)]
	caches := r.promptCaches(ctx, samples)
	for i, s := range samples {
		item := s.recentItem(w.projectionSalt)
		item.PromptCache = caches[i]
		out.Items = append(out.Items, item)
	}
	return out, nil
}
