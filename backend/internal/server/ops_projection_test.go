package server

import (
	"context"
	"crypto/rand"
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
	registerOpsProjection(off, nil)
	require.Equal(t, 404, runProjection(off, projectionRequest(validProjectionQuery, token)).Code)
	t.Setenv("SUB2API_OPS_PROJECTION_TOKEN", token)
	r := gin.New()
	registerOpsProjection(r, nil)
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
	registerOpsProjection(r, nil)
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
	registerOpsProjection(r, &monitoring.OpsRuntime{SampleSink: writer})
	return r, token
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
