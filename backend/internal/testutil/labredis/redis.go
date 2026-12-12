//go:build integration

// Package labredis connects rate-limit tests to dedicated DBs in the local lab.
// The normal integration harness still uses Testcontainers outside the lab.
package labredis

import (
	"os"
	"regexp"
	"testing"

	"github.com/redis/go-redis/v9"
)

func Connect(t *testing.T, db int) *redis.Client {
	t.Helper()
	key := os.Getenv("REDIS_PASSWORD")
	if (db != 14 && db != 15) || !regexp.MustCompile("^r[0-9a-f]{20}$").MatchString(os.Getenv("SUB2LAB_RUN")) ||
		!regexp.MustCompile("^[0-9a-f]{64}$").MatchString(key) || os.Getenv("REDIS_HOST") != "redis" {
		t.Fatal("invalid isolated Redis environment")
	}
	client := redis.NewClient(&redis.Options{Addr: "redis:6379", Password: key, DB: db})
	t.Cleanup(func() { _ = client.Close() })
	if err := client.Ping(t.Context()).Err(); err != nil {
		t.Fatal("isolated Redis unavailable")
	}
	return client
}
