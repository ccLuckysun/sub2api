package repository

import (
	"context"
	"sync/atomic"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/alicebob/miniredis/v2"
	"github.com/alicebob/miniredis/v2/server"
	"github.com/redis/go-redis/v9"
	"github.com/stretchr/testify/require"
)

func TestBuildRedisOptions(t *testing.T) {
	cfg := &config.Config{
		Redis: config.RedisConfig{
			Host:                "localhost",
			Port:                6379,
			Username:            "app-user",
			Password:            "secret",
			DB:                  2,
			DialTimeoutSeconds:  5,
			ReadTimeoutSeconds:  3,
			WriteTimeoutSeconds: 4,
			PoolSize:            100,
			MinIdleConns:        10,
		},
	}

	opts := buildRedisOptions(cfg)
	require.True(t, opts.ContextTimeoutEnabled)
	require.Equal(t, "localhost:6379", opts.Addr)
	require.Equal(t, "app-user", opts.Username)
	require.Equal(t, "secret", opts.Password)
	require.Equal(t, 2, opts.DB)
	require.Equal(t, 5*time.Second, opts.DialTimeout)
	require.Equal(t, 3*time.Second, opts.ReadTimeout)
	require.Equal(t, 4*time.Second, opts.WriteTimeout)
	require.Equal(t, 100, opts.PoolSize)
	require.Equal(t, 10, opts.MinIdleConns)
	require.Nil(t, opts.TLSConfig)

	// Test case with TLS enabled
	cfgTLS := &config.Config{
		Redis: config.RedisConfig{
			Host:      "localhost",
			EnableTLS: true,
		},
	}
	optsTLS := buildRedisOptions(cfgTLS)
	require.NotNil(t, optsTLS.TLSConfig)
	require.Equal(t, "localhost", optsTLS.TLSConfig.ServerName)
}

func TestRedisProbeAndLeaseUseOperationDeadline(t *testing.T) {
	for _, command := range []string{"PING", "EVALSHA"} {
		t.Run(command, func(t *testing.T) {
			r := miniredis.RunT(t)
			opts := buildRedisOptions(&config.Config{Redis: config.RedisConfig{
				ReadTimeoutSeconds: 3, WriteTimeoutSeconds: 3,
			}})
			opts.Addr = r.Addr()
			db := redis.NewClient(opts)
			t.Cleanup(func() { _ = db.Close() })
			c := NewConcurrencyCache(db, 1, 60).(*concurrencyCache)
			ok, err := c.AcquireUserSlot(t.Context(), 1, 1, "owner")
			require.NoError(t, err)
			require.True(t, ok)
			// Read the client's command, but keep the connection open without
			// replying. A refused dial would not exercise the read deadline.
			var seen atomic.Bool
			r.Server().SetPreHook(func(_ *server.Peer, name string, _ ...string) bool {
				if name != command {
					return false
				}
				seen.Store(true)
				return true
			})
			ctx, cancel := context.WithTimeout(t.Context(), 200*time.Millisecond)
			defer cancel()
			start := time.Now()
			if command == "PING" {
				err = db.Ping(ctx).Err()
			} else {
				_, err = c.RefreshSlot(ctx, "user", 1, "owner")
			}
			elapsed := time.Since(start)
			require.True(t, seen.Load())
			require.Error(t, err)
			require.Less(t, elapsed, time.Second, "the shorter request budget must win")
		})
	}
}
