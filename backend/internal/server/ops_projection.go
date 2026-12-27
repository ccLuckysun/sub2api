package server

import (
	"context"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/json"
	"net/http"
	"net/netip"
	"net/url"
	"regexp"
	"strconv"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/monitoring"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
)

const (
	opsProjectionPath    = "/internal/ops/v1/request-projection"
	opsProjectionLimit   = 16 * 1024
	opsProjectionTimeout = 2500 * time.Millisecond
)

var (
	projectionID     = regexp.MustCompile(`^[A-Za-z0-9_.:-]{1,128}$`)
	projectionWindow = regexp.MustCompile(`^([1-9]|[1-5][0-9]|60)$`)
	// Match the client's Selector redaction guard in addition to its ID alphabet.
	sensitiveProjectionID = regexp.MustCompile(`(?i)sk-[a-z0-9._-]{8,}|(?:^|[^a-z0-9_-])(?:pass(?:word|wd)|token|secret|api[_-]?key|authorization|access[_-]?token|refresh[_-]?token):.|(?:^|[^0-9])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?:[^0-9]|$)`)
	projectionIPPart      = regexp.MustCompile(`(?i)[0-9a-f:]+`)
)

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
		!projectionID.MatchString(value) || value == "." || value == ".." || sensitiveProjectionID.MatchString(value) ||
		!projectionWindow.MatchString(q.Get("window_minutes")) {
		return
	}
	for _, part := range projectionIPPart.FindAllString(value, -1) {
		if ip, err := netip.ParseAddr(part); err == nil && ip.Is6() {
			return
		}
	}
	minutes, _ = strconv.Atoi(q.Get("window_minutes"))
	return kind, value, minutes, true
}

// Register before the public CORS, access logging, SPA and JWT middleware.
// Only direct private/loopback peers may query. Never trust a forwarded IP.
func registerOpsProjection(r *gin.Engine, runtime *monitoring.OpsRuntime) {
	var reader projectionReader = (*service.OpsSampleWriter)(nil)
	if runtime != nil && runtime.SampleSink != nil {
		reader, _ = runtime.SampleSink.(projectionReader)
	}
	r.OPTIONS(opsProjectionPath, func(c *gin.Context) { c.AbortWithStatus(http.StatusNotFound) })
	r.GET(opsProjectionPath, projectionHandler(config.LoadOpsProjection().Token, reader))
}

func projectionHandler(token string, reader projectionReader) gin.HandlerFunc {
	configured := token != ""
	expected := sha256.Sum256([]byte("Bearer " + token))
	// One bounded scan at a time. Keep the slot until Redis actually returns,
	// even if a driver ignores cancellation after the HTTP deadline.
	busy := make(chan struct{}, 1)
	return func(c *gin.Context) {
		c.Header("Cache-Control", "no-store")
		req := c.Request
		peer, err := netip.ParseAddrPort(req.RemoteAddr)
		if !configured || err != nil || !(peer.Addr().IsPrivate() || peer.Addr().IsLoopback()) ||
			req.Header.Get("Forwarded") != "" || req.Header.Get("X-Forwarded-For") != "" || req.Header.Get("X-Real-IP") != "" {
			c.AbortWithStatus(http.StatusNotFound)
			return
		}
		auth := sha256.Sum256([]byte(req.Header.Get("Authorization")))
		if len(req.Header.Values("Authorization")) != 1 || subtle.ConstantTimeCompare(auth[:], expected[:]) != 1 {
			c.AbortWithStatus(http.StatusUnauthorized)
			return
		}
		kind, value, minutes, ok := projectionQuery(req.URL.RawQuery)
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
			if reader == nil {
				return
			}
			resp, err := reader.RequestProjection(ctx, kind, value, minutes)
			if err != nil || resp == nil || ctx.Err() != nil {
				return
			}
			if data, err := json.Marshal(resp); err == nil && len(data) <= opsProjectionLimit {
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
