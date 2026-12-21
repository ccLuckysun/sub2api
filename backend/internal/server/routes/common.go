package routes

import (
	"net/http"

	"github.com/Wei-Shaw/sub2api/internal/lifecycle"
	"github.com/Wei-Shaw/sub2api/internal/pkg/sysutil"
	"github.com/Wei-Shaw/sub2api/internal/server/drain"
	"github.com/gin-gonic/gin"
)

// RegisterCommonRoutes 注册通用路由（健康检查、状态等）
func RegisterCommonRoutes(r *gin.Engine) {
	// 健康检查。The drain flag takes precedence during process-level shutdown,
	// while /readyz retains dependency probing for normal readiness checks.
	health := func(c *gin.Context) {
		c.Header(sysutil.BootIDHeader, sysutil.BootID())
		if drain.Draining() {
			c.JSON(http.StatusServiceUnavailable, gin.H{"status": "draining"})
			return
		}
		c.JSON(http.StatusOK, gin.H{"status": "ok"})
	}
	r.GET("/health", health)
	r.HEAD("/health", health)
	r.GET("/livez", health)
	r.HEAD("/livez", health)
	r.GET("/readyz", func(c *gin.Context) {
		c.Header("Cache-Control", "no-store")
		c.Header(sysutil.BootIDHeader, sysutil.BootID())
		ctx := c.Request.Context()
		state := lifecycle.FromContext(ctx)
		if state == nil || !state.Ready(ctx) {
			c.JSON(http.StatusServiceUnavailable, gin.H{"status": "not_ready"})
			return
		}
		c.JSON(http.StatusOK, gin.H{"status": "ready"})
	})

	// Claude Code 遥测日志（忽略，直接返回200）
	r.POST("/api/event_logging/batch", func(c *gin.Context) {
		c.Status(http.StatusOK)
	})

	// Setup status endpoint (always returns needs_setup: false in normal mode)
	// This is used by the frontend to detect when the service has restarted after setup
	r.GET("/setup/status", func(c *gin.Context) {
		c.JSON(http.StatusOK, gin.H{
			"code": 0,
			"data": gin.H{
				"needs_setup": false,
				"step":        "completed",
			},
		})
	})
}
