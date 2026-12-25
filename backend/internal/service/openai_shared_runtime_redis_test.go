//go:build unit

package service_test

import (
	"context"
	"net"
	"sync/atomic"
	"testing"

	"github.com/Wei-Shaw/sub2api/internal/repository"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
	"github.com/stretchr/testify/require"
)

// Inject the real repository from the external test package to avoid an
// import cycle while exercising the gateway's internal scheduling paths.
func TestSharedOpenAIRuntime(t *testing.T) {
	mr := miniredis.RunT(t)
	newClient := func() *redis.Client {
		client := redis.NewClient(&redis.Options{Addr: mr.Addr()})
		t.Cleanup(func() { _ = client.Close() })
		return client
	}
	service.CheckSharedOpenAIRuntime(t, mr, repository.NewGatewayCache(newClient()), repository.NewGatewayCache(newClient()))
	t.Run("timeout", func(t *testing.T) {
		// WithTimeout clones the command hooks but shares the connection pool.
		// Fail the actual dial so every capability sees the timeout.
		var calls atomic.Int64
		client := redis.NewClient(&redis.Options{
			Addr: mr.Addr(), MaxRetries: -1, DialerRetries: 1, PoolSize: 64,
			Dialer: func(context.Context, string, string) (net.Conn, error) {
				calls.Add(1)
				return nil, context.DeadlineExceeded
			},
		})
		t.Cleanup(func() { _ = client.Close() })
		service.CheckOpenAIRuntimeFallback(t, repository.NewGatewayCache(client))
		require.GreaterOrEqual(t, calls.Load(), int64(6))
	})
}
