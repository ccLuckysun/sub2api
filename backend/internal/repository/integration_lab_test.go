//go:build integration

package repository

import (
	"context"
	"fmt"
	"net/url"
	"os"
	"regexp"
	"testing"
	"time"

	"entgo.io/ent/dialect"
	entsql "entgo.io/ent/dialect/sql"
	dbent "github.com/Wei-Shaw/sub2api/ent"
	"github.com/redis/go-redis/v9"
)

// No address or DSN is accepted. Only a dedicated, freshly created regression
// database on the lab network can be used. Never run migrations in the app DB.
func runOnPrivateCompose(m *testing.M) int {
	run := os.Getenv("SUB2LAB_RUN")
	password, cachePassword := os.Getenv("DATABASE_PASSWORD"), os.Getenv("REDIS_PASSWORD")
	key := regexp.MustCompile("^[0-9a-f]{64}$")
	if !regexp.MustCompile("^r[0-9a-f]{20}$").MatchString(run) ||
		!key.MatchString(password) || !key.MatchString(cachePassword) ||
		os.Getenv("DATABASE_HOST") != "pg" || os.Getenv("REDIS_HOST") != "redis" {
		fmt.Fprintln(os.Stderr, "lab environment not verified")
		return 1
	}
	// Some integration fixtures derive per-test schemas via url.Parse.
	dsn := url.URL{
		Scheme: "postgres", Host: "pg:5432", User: url.UserPassword("lab", password),
		Path: "/regression_" + run, RawQuery: "sslmode=disable&TimeZone=UTC",
	}
	integrationDSN = dsn.String()
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	defer cancel()
	var err error
	integrationDB, err = openSQLWithRetry(ctx, integrationDSN, 10*time.Second)
	if err != nil {
		return 1
	}
	defer integrationDB.Close()
	var n int
	if err = integrationDB.QueryRowContext(ctx,
		"SELECT count(*) FROM pg_tables WHERE schemaname = 'public'").Scan(&n); err != nil || n != 0 {
		return 1
	}
	if err = ApplyMigrations(ctx, integrationDB); err != nil {
		return 1
	}
	integrationEntClient = dbent.NewClient(dbent.Driver(entsql.OpenDB(dialect.Postgres, integrationDB)))
	defer integrationEntClient.Close()
	integrationRedis = redis.NewClient(&redis.Options{Addr: "redis:6379", Password: cachePassword, DB: 13})
	defer integrationRedis.Close()
	if size, err := integrationRedis.DBSize(ctx).Result(); err != nil || size != 0 {
		return 1
	}
	return m.Run()
}
