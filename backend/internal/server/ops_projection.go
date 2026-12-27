package server

import (
	"context"
	"crypto/sha256"
	"crypto/subtle"
	"database/sql"
	"encoding/json"
	"net/http"
	"net/netip"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/monitoring"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
)

const (
	opsProjectionPath    = "/internal/ops/v1/request-projection"
	opsRecentSamplesPath = "/internal/ops/v1/recent-samples"
	opsAdminCatalogPath  = "/internal/ops/v1/admin-catalog"
	opsBatchLimit        = 1024 * 1024
	opsProjectionLimit   = service.OpsProjectionMaxBytes
	opsProjectionTimeout = 2500 * time.Millisecond
)

var projectionWindow = regexp.MustCompile(`^([1-9]|[1-5][0-9]|60)$`)

type projectionReader interface {
	RequestProjection(context.Context, string, string, int) (*service.OpsProjectionResponse, error)
}

func projectionQuery(raw string) (kind, value string, minutes int, ok bool) {
	if len(raw) > 1024 {
		return
	}
	q, err := url.ParseQuery(raw)
	if err != nil || len(q) != 3 || len(q["kind"]) != 1 || len(q["value"]) != 1 || len(q["window_minutes"]) != 1 {
		return
	}
	kind, value = q.Get("kind"), q.Get("value")
	if (kind != "client_request_id" && kind != "request_id") ||
		!service.ValidOpsProjectionID(value) || !projectionWindow.MatchString(q.Get("window_minutes")) {
		return
	}
	minutes, _ = strconv.Atoi(q.Get("window_minutes"))
	return kind, value, minutes, true
}

// Register before the public CORS, access logging, SPA and JWT middleware.
// Only direct private/loopback peers may query. Never trust a forwarded IP.
func registerOpsProjection(r *gin.Engine, runtime *monitoring.OpsRuntime, db *sql.DB) {
	var writer *service.OpsSampleWriter
	if runtime != nil {
		writer, _ = runtime.SampleSink.(*service.OpsSampleWriter)
	}
	reader := service.NewOpsProjectionReader(writer, db)
	token := config.LoadOpsProjection().Token
	for _, path := range []string{opsProjectionPath, opsRecentSamplesPath, opsAdminCatalogPath} {
		r.OPTIONS(path, func(c *gin.Context) { c.AbortWithStatus(http.StatusNotFound) })
	}
	r.GET(opsProjectionPath, projectionHandler(token, reader))
	r.GET(opsRecentSamplesPath, opsReadHandler(token, opsBatchLimit, func(raw string) (opsRead[service.OpsRecentSamples], bool) {
		q, ok := opsListQuery(raw, "window_minutes")
		minutes, validWindow := opsNumber(q, "window_minutes", 60, 1440)
		limit, validLimit := opsNumber(q, "limit", 200, 500)
		return func(ctx context.Context) (*service.OpsRecentSamples, error) {
			return reader.RecentSamples(ctx, minutes, limit)
		}, ok && validWindow && validLimit
	}))
	r.GET(opsAdminCatalogPath, opsReadHandler(token, opsBatchLimit, func(raw string) (opsRead[service.OpsAdminCatalog], bool) {
		params, ok := opsListQuery(raw, "q")
		q := params.Get("q")
		limit, validLimit := opsNumber(params, "limit", 50, 200)
		return func(ctx context.Context) (*service.OpsAdminCatalog, error) {
			return reader.AdminCatalog(ctx, q, limit)
		}, ok && validLimit && utf8.ValidString(q) && utf8.RuneCountInString(q) <= 64 && strings.IndexFunc(q, unicode.IsControl) < 0
	}))
}

func opsListQuery(raw, field string) (url.Values, bool) {
	if len(raw) > 1024 {
		return nil, false
	}
	q, err := url.ParseQuery(raw)
	if err != nil {
		return nil, false
	}
	for k, values := range q {
		if (k != "limit" && k != field) || len(values) != 1 {
			return nil, false
		}
	}
	return q, true
}

func opsNumber(q url.Values, field string, fallback, upper int) (int, bool) {
	if !q.Has(field) {
		return fallback, true
	}
	v := q.Get(field)
	n, err := strconv.Atoi(v)
	return n, err == nil && n > 0 && n <= upper && strconv.Itoa(n) == v
}

func projectionHandler(token string, reader projectionReader) gin.HandlerFunc {
	return opsReadHandler(token, opsProjectionLimit, func(raw string) (opsRead[service.OpsProjectionResponse], bool) {
		kind, value, minutes, ok := projectionQuery(raw)
		return func(ctx context.Context) (*service.OpsProjectionResponse, error) {
			return reader.RequestProjection(ctx, kind, value, minutes)
		}, ok
	})
}

type opsRead[T any] func(context.Context) (*T, error)

func opsReadHandler[T any](token string, maxBytes int, parse func(string) (opsRead[T], bool)) gin.HandlerFunc {
	configured := token != ""
	expected := sha256.Sum256([]byte("Bearer " + token))
	// One bounded scan at a time. Keep the slot until Redis actually returns,
	// even if a driver ignores cancellation after the HTTP deadline.
	busy := make(chan struct{}, 1)
	return func(c *gin.Context) {
		c.Header("Cache-Control", "no-store")
		req := c.Request
		peer, err := netip.ParseAddrPort(req.RemoteAddr)
		if err != nil || !(peer.Addr().IsPrivate() || peer.Addr().IsLoopback()) ||
			len(req.Header.Values("Forwarded")) != 0 || len(req.Header.Values("X-Forwarded-For")) != 0 || len(req.Header.Values("X-Real-IP")) != 0 {
			c.AbortWithStatus(http.StatusNotFound)
			return
		}
		if !configured {
			c.AbortWithStatus(http.StatusServiceUnavailable)
			return
		}
		auth := sha256.Sum256([]byte(req.Header.Get("Authorization")))
		if len(req.Header.Values("Authorization")) != 1 || subtle.ConstantTimeCompare(auth[:], expected[:]) != 1 {
			c.AbortWithStatus(http.StatusUnauthorized)
			return
		}
		read, ok := parse(req.URL.RawQuery)
		if !ok {
			c.AbortWithStatus(http.StatusBadRequest)
			return
		}
		select {
		case busy <- struct{}{}:
		default:
			c.AbortWithStatus(http.StatusServiceUnavailable)
			return
		}
		ctx, cancel := context.WithTimeout(req.Context(), opsProjectionTimeout)
		defer cancel()
		done := make(chan []byte, 1)
		go func() {
			var body []byte
			defer func() {
				if recover() != nil {
					body = nil
				}
				<-busy
				done <- body
			}()
			resp, err := read(ctx)
			if err != nil || resp == nil || ctx.Err() != nil {
				return
			}
			if data, err := json.Marshal(resp); err == nil && len(data) <= maxBytes {
				body = data
			}
		}()
		select {
		case <-ctx.Done():
			c.AbortWithStatus(http.StatusServiceUnavailable)
		case body := <-done:
			if len(body) == 0 || ctx.Err() != nil {
				c.AbortWithStatus(http.StatusServiceUnavailable)
				return
			}
			c.Data(http.StatusOK, "application/json; charset=utf-8", body)
		}
	}
}
