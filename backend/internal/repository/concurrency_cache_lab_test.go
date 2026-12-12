//go:build labtest

package repository

import (
	"os"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
	"github.com/stretchr/testify/require"
)

// Only run inside the isolated Compose network. Never inherit a Redis address
// or flush a database; each check uses new synthetic IDs in a separate DB.
func labLeaseCache(t *testing.T) *concurrencyCache {
	t.Helper()
	password := os.Getenv("REDIS_PASSWORD")
	require.NotEmpty(t, password, "lab credentials required")
	db := redis.NewClient(&redis.Options{Addr: "redis:6379", Password: password, DB: 12})
	t.Cleanup(func() { _ = db.Close() })
	require.NoError(t, db.Ping(t.Context()).Err())
	return NewConcurrencyCache(db, 1, 60).(*concurrencyCache)
}

func TestLabA04(t *testing.T) {
	checkWaiterTokens(t, labLeaseCache(t), time.Now().UnixNano())
}

func TestLabA05(t *testing.T) {
	checkLateLeases(t, labLeaseCache(t), time.Now().UnixNano())
}
