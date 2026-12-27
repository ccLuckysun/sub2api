package service

import (
	"encoding/json"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/DATA-DOG/go-sqlmock"
	"github.com/stretchr/testify/require"
)

func TestOpsProjectionOutcomePriority(t *testing.T) {
	for _, tc := range []struct {
		result, terminal, reason string
		frame                    *bool
		wantResult, wantOutcome  string
	}{
		{"success", "stream_error", "", new(true), "success", "completed"},
		{"ok", "stream_error", "unknown", new(true), "success", "completed"},
		{"success", "stream_error", "", nil, "success", "unknown"},
		{"success", "stream_error", "", new(false), "success", "unknown"},
		{"success", "completed", "", nil, "success", "completed"},
		{"timeout", "stream_error", "upstream_read_timeout", new(true), "failed", "upstream_read_timeout"},
		{"client_abort", "completed", "client_abort_during_response", new(true), "aborted", "client_abort_during_response"},
		{"gateway_error", "completed", "stream_error", new(true), "failed", "stream_error"},
		{"upstream_error", "stream_error", "", new(false), "failed", "stream_error"},
		{"untrusted", "untrusted", "untrusted", nil, "unknown", "unknown"},
	} {
		s := projectionSample(t)
		s.Result, s.FailureReason = &tc.result, &tc.reason
		s.Projection.Terminal, s.Projection.StreamTerminalFrameSeen = tc.terminal, tc.frame
		w := newOpsSampleWriterWithStore(nil, 100, 1)
		row := w.ringSample(s)
		c := row.recentItem("")
		p := row.project(row.candidate(), "")
		require.Equal(t, c.projectionDetails, p.projectionDetails)
		require.Equal(t, tc.wantResult, c.Result)
		require.Equal(t, tc.wantOutcome, c.StreamOutcome)
		require.Equal(t, tc.wantOutcome, p.StreamTerminalStatus)
		require.Equal(t, tc.frame, c.StreamTerminalFrameSeen)
		if c.StreamOutcome == "completed" || c.StreamOutcome == "unknown" {
			require.Nil(t, p.FailureReasonCode)
			require.Nil(t, c.FailureCode)
		} else {
			require.Equal(t, c.StreamOutcome, *c.FailureCode)
			require.Equal(t, c.StreamOutcome, *p.FailureReasonCode)
		}
	}
}

func TestOpsProjectionBatchUsage(t *testing.T) {
	s := projectionSample(t)
	store := &sampleRingStoreStub{}
	w := newOpsSampleWriterWithStore(store, 100, 1)
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer db.Close()
	r := NewOpsProjectionReader(w, db)
	base := time.Now().Add(-time.Minute)
	add := func(id, client string, key, uid int64, age time.Duration) {
		s.RequestID = id
		s.APIKeyID, s.UserID = &key, &uid
		s.ClientRequestID = &client
		s.ObservedAt = base.Add(-age)
		b, err := json.Marshal(w.ringSample(s))
		require.NoError(t, err)
		store.items = append(store.items, string(b))
	}
	add("one", "obsolete", 17, 5, time.Minute)
	add("two", "  ", 17, 5, time.Second)
	add("one", " corr ", 17, 5, 0)
	add("three", "corr", 18, 5, 2*time.Second)
	add("four", "zero", 17, 5, 3*time.Second)
	add("five", "mismatch", 17, 6, 4*time.Second)
	add("six", "absent", 17, 5, 5*time.Second)
	add("old", "old", 17, 5, 2*time.Hour)
	add("future", "future", 17, 5, -time.Hour)
	store.items = append(store.items, "invalid")
	cols := []string{"api_key_id", "request_id", "user_id", "input_tokens", "cache_read_tokens", "cache_creation_tokens"}
	const query = `SELECT api_key_id, request_id, user_id, input_tokens, cache_read_tokens, cache_creation_tokens FROM usage_logs WHERE \(api_key_id, request_id\) IN`
	mock.ExpectQuery(query).WithArgs(17, "client:corr", 17, "local:two", 18, "client:corr", 17, "client:zero", 17, "client:mismatch", 17, "client:absent").WillReturnRows(
		sqlmock.NewRows(cols).AddRow(17, "client:corr", 5, 1200, 9600, 0).AddRow(17, "local:two", 5, 50, 0, 10).
			AddRow(18, "client:corr", 5, 30, 0, 0).AddRow(17, "client:zero", 5, 0, 0, 0).AddRow(17, "client:mismatch", 5, 90, 900, 0))
	out, err := r.RecentSamples(t.Context(), 60, 500)
	require.NoError(t, err)
	require.Equal(t, 10, out.TotalInRing)
	require.Len(t, out.Items, 6)
	for i, status := range []string{"hit", "creation_only", "miss", "not_applicable"} {
		c := out.Items[i]
		require.Equal(t, base.Add(-time.Duration(i)*time.Second).UTC(), c.Time)
		require.NotNil(t, c.PromptCache)
		require.Equal(t, status, c.PromptCache.Status)
		if i != 0 {
			require.Zero(t, c.PromptCache.CacheHitRatio)
		}
	}
	require.Equal(t, 0.8889, out.Items[0].PromptCache.CacheHitRatio)
	require.Nil(t, out.Items[4].PromptCache)
	require.Nil(t, out.Items[5].PromptCache)
	mock.ExpectQuery(query).WithArgs(18, "client:corr").WillReturnRows(sqlmock.NewRows(cols).AddRow(18, "client:corr", 5, 30, 40, 30))
	match, err := r.RequestProjection(t.Context(), "request_id", "three", 60)
	require.NoError(t, err)
	require.Equal(t, 0.4, match.Projection.PromptCache.CacheHitRatio)
	mock.ExpectQuery(query).WillReturnError(errors.New("private"))
	out, err = r.RecentSamples(t.Context(), 60, 1)
	require.NoError(t, err)
	require.Len(t, out.Items, 1)
	require.Nil(t, out.Items[0].PromptCache)
	mock.ExpectQuery(query).WillDelayFor(time.Second).WillReturnRows(sqlmock.NewRows(cols))
	start := time.Now()
	match, err = r.RequestProjection(t.Context(), "request_id", "three", 60)
	require.NoError(t, err)
	require.Less(t, time.Since(start), 900*time.Millisecond)
	require.Nil(t, match.Projection.PromptCache)
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestOpsProjectionRecentSampleIdentity(t *testing.T) {
	s := projectionSample(t)
	store := &sampleRingStoreStub{}
	w := newOpsSampleWriterWithStore(store, 100, 1)
	s.UserID = new(int64(9))
	s.Model = new("gpt-4o+v1")
	s.RequestID = strings.Repeat("a", 128)
	s.Node = new("prod-app-a-1")
	s.BytesInWire = new(int64(6 << 20))
	row := w.ringSample(s)
	item := row.recentItem(w.projectionSalt)
	require.Equal(t, *row.FinalSlot, *item.AccountSlotAnon)
	require.Equal(t, 1, item.AccountSwitches)
	require.Equal(t, "U9", *item.UserRef)
	require.Equal(t, "K17", *item.KeyRef)
	require.Equal(t, s.RequestID, item.RequestID)
	require.Equal(t, "corr", *item.ClientRequestID)
	require.Equal(t, "gpt-4o+v1", *item.Model)
	require.EqualValues(t, 6<<20, *item.Bytes.RequestBytes)
	require.Nil(t, row.recentItem("").AccountSlotAnon)
	raw, err := json.Marshal(item)
	require.NoError(t, err)
	var fields map[string]any
	require.NoError(t, json.Unmarshal(raw, &fields))
	allowed := []string{"request_id", "client_request_id", "model", "account_slot_anon", "account_switches",
		"user_ref", "key_ref", "time", "pod", "http_status", "result", "stream_terminal_frame_seen", "stream_outcome",
		"failure_code", "timing_ms", "phases_ms", "ttft_ms", "bytes", "prompt_cache", "endpoint_class", "protocol"}
	require.Len(t, fields, len(allowed))
	for _, key := range allowed {
		require.Contains(t, fields, key)
	}
	row.FinalSlot = new("raw-account")
	require.Equal(t, *row.InitialSlot, *row.recentItem(w.projectionSalt).AccountSlotAnon)
	row.InitialSlot = nil
	require.Nil(t, row.recentItem(w.projectionSalt).AccountSlotAnon)
	add := func(row opsRingSample) {
		b, err := json.Marshal(row)
		require.NoError(t, err)
		store.items = append(store.items, string(b))
	}
	add(row)
	row.ObservedAt = row.ObservedAt.Add(-time.Second)
	row.APIKeyID = new(int64(2))
	add(row)
	row.Node = new("prod-app-b-2")
	add(row)
	for _, bad := range []string{"", ".", "..", "a b", "a/b", "a@b", "192.0.2.1", "2001:db8::1", "sk-" + strings.Repeat("a", 28), "SK-test", "token:abc", "bad\nvalue", strings.Repeat("a", 129)} {
		row.RequestID = bad
		row.ClientRequestID = &bad
		row.Model = &bad
		add(row)
		c := row.recentItem(w.projectionSalt)
		require.Nil(t, c.ClientRequestID, bad)
		require.Nil(t, c.Model, bad)
	}
	out, err := NewOpsProjectionReader(w, nil).RecentSamples(t.Context(), 60, 100)
	require.NoError(t, err)
	require.Len(t, out.Items, 2)
	require.Equal(t, "prod-app-a-1", out.Items[0].Pod)
	require.Equal(t, "K17", *out.Items[0].KeyRef)
	require.Equal(t, "prod-app-b-2", out.Items[1].Pod)
	require.Equal(t, out.Items[0].RequestID, out.Items[1].RequestID)
}

func TestOpsProjectionProtocolContract(t *testing.T) {
	s := projectionSample(t)
	w := newOpsSampleWriterWithStore(nil, 100, 1)
	row := w.ringSample(s)
	for _, protocol := range []string{"http", "https", "ws", "wss", "websocket", "sse"} {
		row.Meta.Protocol = protocol
		require.Equal(t, protocol, *row.recentItem("").Protocol)
		require.Equal(t, protocol, *row.project(row.candidate(), "").Protocol)
	}
	row.Meta.Protocol = "unknown"
	require.Nil(t, row.recentItem("").Protocol)
	require.Nil(t, row.project(row.candidate(), ""))
	row.Meta = nil
	require.Nil(t, row.recentItem("").Protocol)
	require.Equal(t, "http", *row.project(row.candidate(), "").Protocol)
	for _, endpoint := range []string{"images", "embeddings", "private"} {
		row.EndpointClass = &endpoint
		require.Equal(t, "other", row.recentItem("").EndpointClass)
		require.Nil(t, row.project(row.candidate(), ""))
	}
}
