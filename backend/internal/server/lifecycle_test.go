package server

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/lifecycle"
	"github.com/Wei-Shaw/sub2api/internal/server/routes"
	"github.com/gin-gonic/gin"
	"github.com/stretchr/testify/require"
)

func TestLifecycleProbesAndAdmission(t *testing.T) {
	var broken atomic.Int32
	dependency := func(id int32) func(context.Context) error {
		return func(context.Context) error {
			if broken.Load() == id {
				return errors.New("private database address")
			}
			return nil
		}
	}
	s := lifecycle.New(time.Second, dependency(1), dependency(2))
	r := gin.New()
	r.Use(lifecycleMiddleware(s))
	routes.RegisterCommonRoutes(r)
	r.GET("/work", func(c *gin.Context) {
		require.Same(t, s, lifecycle.FromContext(c.Request.Context()))
		c.Status(http.StatusNoContent)
	})
	check := func(path string, status int, body string) {
		t.Helper()
		w := httptest.NewRecorder()
		r.ServeHTTP(w, httptest.NewRequest(http.MethodGet, path, nil))
		require.Equal(t, status, w.Code, path)
		require.Equal(t, body, w.Body.String())
	}
	const live = `{"status":"ok"}`
	const ready = `{"status":"ready"}`
	const offline = `{"status":"not_ready"}`
	check("/readyz", 503, offline)
	check("/work", 503, offline)
	s.MarkInitialized()
	for _, id := range []int32{1, 2} {
		broken.Store(id)
		check("/health", 200, live)
		check("/livez", 200, live)
		check("/readyz", 503, offline)
		broken.Store(0)
		check("/readyz", 200, ready)
	}
	s.Withdraw()
	check("/readyz", 503, offline)
	check("/work", 204, "")
	s.StopAdmission()
	check("/health", 200, live)
	check("/livez", 200, live)
	check("/readyz", 503, offline)
	check("/work", 503, offline)
}
