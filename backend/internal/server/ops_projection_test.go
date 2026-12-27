package server

import (
	"context"
	"crypto/rand"
	"database/sql"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/monitoring"
	"github.com/Wei-Shaw/sub2api/internal/server/middleware"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/alicebob/miniredis/v2"
	"github.com/gin-gonic/gin"
	"github.com/redis/go-redis/v9"
	"github.com/stretchr/testify/require"
	_ "modernc.org/sqlite"
)

const validProjectionQuery = "kind=request_id&value=req&window_minutes=15"

func projectionRequest(raw, token string) *http.Request {
	req := httptest.NewRequest(http.MethodGet, opsProjectionPath+"?"+raw, nil)
	req.RemoteAddr = "10.1.2.3:45321"
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	return req
}

func runProjection(r http.Handler, req *http.Request) *httptest.ResponseRecorder {
	w := httptest.NewRecorder()
	r.ServeHTTP(w, req)
	return w
}

func TestOpsProjectionAccess(t *testing.T) {
	token := rand.Text()
	t.Setenv("SUB2API_OPS_PROJECTION_TOKEN", " ")
	off := gin.New()
	registerOpsProjection(off, nil, nil)
	require.Equal(t, 503, runProjection(off, projectionRequest(validProjectionQuery, token)).Code)
	t.Setenv("SUB2API_OPS_PROJECTION_TOKEN", token)
	r := gin.New()
	registerOpsProjection(r, nil, nil)
	r.Use(middleware.CORS(config.CORSConfig{AllowedOrigins: []string{"*"}}))
	for _, auth := range []string{"", rand.Text()} {
		w := runProjection(r, projectionRequest(validProjectionQuery, auth))
		require.Equal(t, 401, w.Code)
		require.Empty(t, w.Body.String())
	}
	req := projectionRequest(validProjectionQuery, token)
	req.Header.Add("Authorization", "Bearer "+rand.Text())
	require.Equal(t, 401, runProjection(r, req).Code)
	req = projectionRequest(validProjectionQuery, token)
	req.RemoteAddr = "192.0.2.1:1234"
	require.Equal(t, 404, runProjection(r, req).Code)
	req = projectionRequest(validProjectionQuery, token)
	req.Header.Set("X-Forwarded-For", "10.0.0.1")
	require.Equal(t, 404, runProjection(r, req).Code)
	req = projectionRequest(validProjectionQuery, token)
	req.Header.Set("Origin", "https://fixture.invalid")
	w := runProjection(r, req)
	require.Equal(t, 200, w.Code)
	require.Equal(t, "no-store", w.Header().Get("Cache-Control"))
	require.Empty(t, w.Header().Get("Access-Control-Allow-Origin"))
	require.Contains(t, w.Body.String(), `"sample_source_status":"disabled"`)
	req.Method = http.MethodOptions
	w = runProjection(r, req)
	require.Equal(t, 404, w.Code)
	require.Empty(t, w.Header().Get("Access-Control-Allow-Origin"))
}

func TestOpsProjectionQuery(t *testing.T) {
	token := rand.Text()
	t.Setenv("SUB2API_OPS_PROJECTION_TOKEN", token)
	r := gin.New()
	registerOpsProjection(r, nil, nil)
	check := func(raw string, code int) {
		t.Helper()
		w := runProjection(r, projectionRequest(raw, token))
		require.Equal(t, code, w.Code)
		if code != 200 {
			require.Empty(t, w.Body.String())
		}
	}
	for _, v := range []string{"", " ", "\t", "\n", "\x00", "a/b", "a?", "ü", ".", "..", "a@b", "a b", strings.Repeat("a", 129), "192.0.2.1", "2001:db8::1", "sk-" + strings.Repeat("x", 9), "token:example"} {
		check("kind=request_id&value="+url.QueryEscape(v)+"&window_minutes=1", 400)
	}
	for _, v := range []string{"", "0", "-1", "61", "1.5", "%2B1", "1e1", "%201", "01"} {
		check("kind=request_id&value=a&window_minutes="+v, 400)
	}
	for _, raw := range []string{"", "kind=request_id&value=req", "kind=other&value=req&window_minutes=3",
		validProjectionQuery + "&value=req", validProjectionQuery + "&extra=1", validProjectionQuery + "&kind=request_id",
		validProjectionQuery + "&window_minutes=1", validProjectionQuery + "&%zz", validProjectionQuery + "&bad;key"} {
		check(raw, 400)
	}
	check("kind=client_request_id&value=AZaz09_.:-&window_minutes=60", 200)
	check("kind=request_id&value="+strings.Repeat("x", 128)+"&window_minutes=1", 200)
}

type projectionReadFunc func(context.Context) (*service.OpsProjectionResponse, error)

func (f projectionReadFunc) RequestProjection(ctx context.Context, _ string, _ string, _ int) (*service.OpsProjectionResponse, error) {
	return f(ctx)
}

func TestOpsProjectionFailureIsolation(t *testing.T) {
	token := rand.Text()
	for _, read := range []projectionReadFunc{
		func(context.Context) (*service.OpsProjectionResponse, error) {
			return nil, errors.New("fixture-private")
		},
		func(context.Context) (*service.OpsProjectionResponse, error) { panic("fixture-private") },
		func(context.Context) (*service.OpsProjectionResponse, error) {
			return &service.OpsProjectionResponse{SchemaVersion: strings.Repeat("x", 16385)}, nil
		},
	} {
		r := gin.New()
		r.GET(opsProjectionPath, projectionHandler(token, read))
		w := runProjection(r, projectionRequest(validProjectionQuery, token))
		require.Equal(t, 503, w.Code)
		require.Empty(t, w.Body.String())
	}
	r := gin.New()
	release := make(chan struct{})
	defer close(release)
	deadline := make(chan time.Time, 1)
	r.GET(opsProjectionPath, projectionHandler(token, projectionReadFunc(func(ctx context.Context) (*service.OpsProjectionResponse, error) {
		d, _ := ctx.Deadline()
		deadline <- d
		<-release // deliberately ignore cancellation
		return nil, nil
	})))
	start := time.Now()
	w := runProjection(r, projectionRequest(validProjectionQuery, token))
	require.Equal(t, 503, w.Code)
	require.Less(t, time.Since(start), 3*time.Second)
	require.WithinDuration(t, start.Add(opsProjectionTimeout), <-deadline, 200*time.Millisecond)
	start = time.Now()
	require.Equal(t, 503, runProjection(r, projectionRequest(validProjectionQuery, token)).Code)
	require.Less(t, time.Since(start), time.Second)
}

func projectionFixtureRouter(t *testing.T) (*gin.Engine, string) {
	t.Helper()
	token := rand.Text()
	t.Setenv("SUB2API_OPS_PROJECTION_TOKEN", token)
	t.Setenv("SUB2API_OPS_PROJECTION_SALT", rand.Text())
	db := miniredis.RunT(t)
	client := redis.NewClient(&redis.Options{Addr: db.Addr(), ContextTimeoutEnabled: true})
	t.Cleanup(func() { _ = client.Close() })
	writer := service.NewOpsSampleWriter(client, 200, 1)
	writer.Start()
	defer writer.Stop()
	for _, term := range []string{"completed", "client_abort_during_response", "upstream_read_timeout", "stream_error", "unknown"} {
		s := monitoring.OpsSample{
			RequestID: term, ClientRequestID: new("shared"), ObservedAt: time.Now().UTC(),
			EndpointClass: new("responses"), HTTPStatus: new(200), Node: new("fixture-pod"),
			APIKeyID: new(int64(123)), AccountID: new(int64(42)), AttemptCount: new(1),
			BodyReadMs: new(1), WaitMs: new(2), GatewayMs: new(3), UpstreamMs: new(4), ResponseMs: new(5), FinishMs: new(6),
			HeadersEndMs: new(8), FirstContentTokenMs: new(9), BytesInWire: new(int64(10)), BytesRespDownstream: new(int64(11)),
			Projection: &monitoring.OpsProjectionMeta{Node: "fixture-node", Protocol: "http", InitialAccountID: 42, Terminal: term, StreamEOFSeen: new(false)},
		}
		require.True(t, writer.Submit(s))
	}
	r := gin.New()
	registerOpsProjection(r, &monitoring.OpsRuntime{SampleSink: writer}, nil)
	return r, token
}

func TestOpsProjectionPrivateEndpoints(t *testing.T) {
	token := rand.Text()
	for _, path := range []string{opsProjectionPath, opsRecentSamplesPath, opsAdminCatalogPath} {
		t.Run(path, func(t *testing.T) {
			get := func(auth string) *http.Request {
				req := projectionRequest(validProjectionQuery, auth)
				req.URL.Path = path
				if path != opsProjectionPath {
					req.URL.RawQuery = ""
				}
				return req
			}
			t.Setenv("SUB2API_OPS_PROJECTION_TOKEN", "")
			off := gin.New()
			registerOpsProjection(off, nil, nil)
			require.Equal(t, 503, runProjection(off, get(token)).Code)
			t.Setenv("SUB2API_OPS_PROJECTION_TOKEN", token)
			r := gin.New()
			registerOpsProjection(r, &monitoring.OpsRuntime{SampleSink: service.NewOpsSampleWriter(nil, 20, 1)}, nil)
			r.Use(middleware.CORS(config.CORSConfig{AllowedOrigins: []string{"*"}}))
			for _, auth := range []string{"", "admin.jwt.invalid", rand.Text()} {
				req := get(auth)
				req.Header.Set("Origin", "https://fixture.invalid")
				w := runProjection(r, req)
				require.Equal(t, 401, w.Code)
				require.Empty(t, w.Header().Get("Access-Control-Allow-Origin"))
				require.Empty(t, w.Body.String())
			}
			req := get(token)
			req.Header.Add("Authorization", "Bearer "+token)
			require.Equal(t, 401, runProjection(r, req).Code)
			req = get(token)
			req.RemoteAddr = "192.0.2.1:3333"
			require.Equal(t, 404, runProjection(r, req).Code)
			req = get(token)
			req.Header.Set("Forwarded", "for=10.0.0.1")
			require.Equal(t, 404, runProjection(r, req).Code)
			req = get(token)
			req.Method = http.MethodOptions
			require.Equal(t, 404, runProjection(r, req).Code)
			w := runProjection(r, get(token))
			require.Equal(t, 503, w.Code)
			require.Empty(t, w.Body.String())
			require.Equal(t, "no-store", w.Header().Get("Cache-Control"))
		})
	}
}

func TestOpsProjectionBatchHTTPContract(t *testing.T) {
	token := rand.Text()
	t.Setenv("SUB2API_OPS_PROJECTION_TOKEN", token)
	db, err := sql.Open("sqlite", ":memory:")
	require.NoError(t, err)
	defer db.Close()
	db.SetMaxOpenConns(1)
	exec := func(q string, args ...any) {
		_, err := db.Exec(q, args...)
		require.NoError(t, err)
	}
	exec("CREATE TABLE users(id INTEGER,username TEXT,email TEXT,deleted_at TEXT,password_hash TEXT)")
	exec("CREATE TABLE api_keys(id INTEGER,user_id INTEGER,name TEXT,key TEXT,deleted_at TEXT)")
	exec("CREATE TABLE usage_logs(api_key_id INTEGER,request_id TEXT,user_id INTEGER,input_tokens INTEGER,cache_read_tokens INTEGER,cache_creation_tokens INTEGER)")
	exec("INSERT INTO usage_logs VALUES (11,'client:corr',1,1200,9600,0)")
	exec("INSERT INTO users VALUES (1,?,'admin@example.invalid',NULL,'private-hash'),(2,'Bob','other@example.invalid',NULL,'private-hash'),(3,'removed','removed',1,'private-hash')", "Ad\nmin")
	rawKey := "sk-" + strings.Repeat("a", 5) + "private-middle" + "1234"
	exec("INSERT INTO api_keys VALUES (11,1,?,?,NULL),(12,2,'other','tiny',NULL),(13,1,'deleted',?,1),(14,3,'deleted-owner',?,NULL),(15,2,'empty','',NULL)", "Bot\t"+strings.Repeat("名", 70), rawKey, rawKey, rawKey)
	redisDB := miniredis.RunT(t)
	client := redis.NewClient(&redis.Options{Addr: redisDB.Addr()})
	defer client.Close()
	writer := service.NewOpsSampleWriter(client, 1000, 1)
	writer.Start()
	s := monitoring.OpsSample{
		ObservedAt: time.Now().Add(-time.Second), RequestID: "req-1", ClientRequestID: new("corr"),
		APIKeyID: new(int64(11)), UserID: new(int64(1)), Result: new("success"), HTTPStatus: new(200), EndpointClass: new("chat"),
		UserEmail: new("admin@example.invalid"), APIKeyName: new("private-name"), APIKeyMasked: new("private-mask"),
		AccountName: new("private-account"), ErrorMessage: new("private-error"), Endpoint: new("https://private.invalid/"), Model: new("gpt-4o"),
		HeadersEndMs: new(42), FirstContentTokenMs: new(99), BytesInWire: new(int64(12345)),
		Projection: &monitoring.OpsProjectionMeta{Protocol: "sse", Terminal: "stream_error", StreamEOFSeen: new(false), StreamTerminalFrameSeen: new(true)},
	}
	require.True(t, writer.Submit(s))
	writer.Stop()
	r := gin.New()
	registerOpsProjection(r, &monitoring.OpsRuntime{SampleSink: writer}, db)
	get := func(path, query string, code int) map[string]any {
		t.Helper()
		req := projectionRequest(query, token)
		req.URL.Path = path
		w := runProjection(r, req)
		require.Equal(t, code, w.Code, path+"?"+query)
		require.Equal(t, "no-store", w.Header().Get("Cache-Control"))
		if code != 200 {
			require.Empty(t, w.Body.String())
			return nil
		}
		for _, s := range []string{rawKey, "private-middle", "private-hash", "tiny", "deleted", "removed", "password_hash"} {
			require.NotContains(t, w.Body.String(), s)
		}
		if path != opsAdminCatalogPath {
			for _, s := range []string{"private", "admin@", "example.invalid", "Bot", "1234…", "sk-", "api_key_id", "username", "key_masked", "user_email"} {
				require.NotContains(t, w.Body.String(), s)
			}
		}
		var data map[string]any
		require.NoError(t, json.Unmarshal(w.Body.Bytes(), &data))
		return data
	}
	for _, raw := range []string{"window_minutes=0", "window_minutes=1441", "limit=0", "limit=501", "limit=abc", "limit=", "limit=1&limit=2", "window_minutes=-1", "q=1", "limit=%2B1", "window_minutes=1.5"} {
		get(opsRecentSamplesPath, raw, 400)
	}
	for _, raw := range []string{"q=%00", "q=%09", "q=%C2%85", "q=%FF", "q=" + url.QueryEscape(strings.Repeat("名", 65)), "q=1&q=2", "limit=0", "limit=201", "window_minutes=1", "limit=-1", "limit=1.1"} {
		get(opsAdminCatalogPath, raw, 400)
	}
	get(opsRecentSamplesPath, "window_minutes=1440&limit=500", 200)
	got := get(opsRecentSamplesPath, "", 200)
	require.Len(t, got, 5)
	require.Equal(t, "1.1", got["schema_version"])
	require.Equal(t, 60.0, got["window_minutes"])
	require.Equal(t, 1.0, got["total_in_ring"])
	require.True(t, strings.HasSuffix(got["generated_at"].(string), "Z"))
	item := got["items"].([]any)[0].(map[string]any)
	require.Equal(t, "req-1", item["request_id"])
	require.Equal(t, "corr", item["client_request_id"])
	require.Equal(t, "gpt-4o", item["model"])
	require.Equal(t, "completed", item["stream_outcome"])
	require.Equal(t, false, item["bytes"].(map[string]any)["stream_eof_seen"])
	require.Equal(t, 12345.0, item["bytes"].(map[string]any)["request_bytes"])
	require.Equal(t, true, item["stream_terminal_frame_seen"])
	require.Equal(t, 42.0, item["timing_ms"].(map[string]any)["headers_end_ms"])
	require.Equal(t, 99.0, item["ttft_ms"].(map[string]any)["first_content_token"])
	require.Len(t, item["phases_ms"], 6)
	require.Equal(t, map[string]any{"input_tokens": 1200.0, "cache_read_tokens": 9600.0, "cache_creation_tokens": 0.0, "cache_hit_ratio": 0.8889, "status": "hit"}, item["prompt_cache"])
	proj := get(opsProjectionPath, "kind=client_request_id&value=corr&window_minutes=60", 200)["projection"].(map[string]any)
	for _, key := range []string{"request_id", "client_request_id", "model", "failure_stage"} {
		require.NotContains(t, proj, key)
	}
	require.Equal(t, item["prompt_cache"], proj["prompt_cache"])
	require.Equal(t, "completed", proj["stream_terminal_status"])
	require.Nil(t, proj["failure_reason_code"])
	catalog := get(opsAdminCatalogPath, "limit=1", 200)
	require.Len(t, catalog, 4)
	require.Equal(t, "1.0", catalog["schema_version"])
	require.True(t, strings.HasSuffix(catalog["generated_at"].(string), "Z"))
	require.Equal(t, []any{map[string]any{"user_id": 1.0, "user_ref": "U1", "username": "Admin", "email": "admin@example.invalid", "active_in_ring": true}}, catalog["users"])
	masked := rawKey[:8] + "…1234"
	require.Equal(t, []any{map[string]any{"api_key_id": 11.0, "key_ref": "K11", "user_id": 1.0, "user_ref": "U1", "username": "Admin", "user_email": "admin@example.invalid", "name": "Bot" + strings.Repeat("名", 61), "key_masked": masked, "active_in_ring": true}}, catalog["api_keys"])
	for _, q := range []string{"ADMIN@", "boT", "11", strings.ToUpper(masked), "…1234"} {
		got := get(opsAdminCatalogPath, "q="+url.QueryEscape(q), 200)
		require.Equal(t, catalog["api_keys"], got["api_keys"])
	}
	get(opsAdminCatalogPath, "q="+url.QueryEscape(strings.Repeat("名", 64)), 200)
	for _, q := range []string{"private-middle", "tiny", "%", "_", "' OR TRUE --"} {
		got := get(opsAdminCatalogPath, "q="+url.QueryEscape(q), 200)
		require.Empty(t, got["api_keys"])
		require.Empty(t, got["users"])
	}
	other := get(opsAdminCatalogPath, "q=bOb&limit=200", 200)
	require.Len(t, other["users"], 1)
	keys := other["api_keys"].([]any)
	require.Len(t, keys, 2)
	require.Equal(t, "", keys[0].(map[string]any)["key_masked"])
	require.Equal(t, "…", keys[1].(map[string]any)["key_masked"])
	require.Equal(t, false, keys[1].(map[string]any)["active_in_ring"])
	exec("DROP TABLE usage_logs")
	item = get(opsRecentSamplesPath, "limit=1", 200)["items"].([]any)[0].(map[string]any)
	require.Contains(t, item, "prompt_cache")
	require.Nil(t, item["prompt_cache"])
}

func TestOpsProjectionHTTPContract(t *testing.T) {
	r, token := projectionFixtureRouter(t)
	for _, term := range []string{"completed", "client_abort_during_response", "upstream_read_timeout", "stream_error", "unknown", "absent", "shared"} {
		kind := "request_id"
		if term == "shared" {
			kind = "client_request_id"
		}
		w := runProjection(r, projectionRequest("kind="+kind+"&value="+term+"&window_minutes=1", token))
		require.Equal(t, 200, w.Code)
		require.LessOrEqual(t, w.Body.Len(), 16*1024)
		var data map[string]any
		require.NoError(t, json.Unmarshal(w.Body.Bytes(), &data))
		require.Equal(t, "1.0", data["schema_version"])
		require.Equal(t, "ok", data["sample_source_status"])
		require.Len(t, data, 6)
		require.True(t, strings.HasSuffix(data["observed_at"].(string), "Z"))
		switch term {
		case "shared":
			require.Equal(t, "ambiguous_candidates", data["match_status"])
			require.Nil(t, data["projection"])
			require.Len(t, data["candidates"], 5)
		case "absent":
			require.Equal(t, "not_found", data["match_status"])
			require.Nil(t, data["projection"])
			require.Equal(t, []any{}, data["candidates"])
		default:
			require.Equal(t, "unique_match", data["match_status"])
			require.Equal(t, []any{}, data["candidates"])
			p := data["projection"].(map[string]any)
			require.Equal(t, term, p["stream_terminal_status"])
			pool := p["account_pool"].(map[string]any)
			require.Regexp(t, `^Acct#[0-9a-f]{8}$`, pool["initial_slot_anon"])
			require.Equal(t, pool["initial_slot_anon"], pool["final_slot_anon"])
		}
	}
}
