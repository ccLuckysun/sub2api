//go:build labtest

package repository

import (
	"context"
	"database/sql"
	"fmt"
	"os"
	"regexp"
	"strconv"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/service"
	_ "github.com/lib/pq"
)

// TestLabA09 only runs in the verified B container. It never accepts a database
// address or a credential from the test driver. All billing effects are confined
// to two related synthetic users created by the same isolated run.
func TestLabA09(t *testing.T) {
	run := os.Getenv("SUB2LAB_RUN")
	password := os.Getenv("DATABASE_PASSWORD")
	marker := os.Getenv("SUB2LAB_A09_MARKER")
	keyID, err1 := strconv.ParseInt(os.Getenv("SUB2LAB_A09_KEY"), 10, 64)
	raceID, err2 := strconv.ParseInt(os.Getenv("SUB2LAB_A09_RACE_KEY"), 10, 64)
	if !regexp.MustCompile("^r[0-9a-f]{20}$").MatchString(run) ||
		!regexp.MustCompile("^[0-9a-f]{64}$").MatchString(password) ||
		!regexp.MustCompile("^a09-[0-9a-f]{12}-a0$").MatchString(marker) ||
		os.Getenv("INSTANCE_ID") != "b" || os.Getenv("DATABASE_HOST") != "pg" ||
		os.Getenv("DATABASE_USER") != "lab" || os.Getenv("DATABASE_DBNAME") != "lab" ||
		err1 != nil || err2 != nil || keyID <= 0 || raceID <= 0 || keyID == raceID {
		t.Fatal("lab billing fixture not verified")
	}

	ctx, cancel := context.WithTimeout(t.Context(), 30*time.Second)
	defer cancel()
	appName := "billing_" + run
	db, err := sql.Open("postgres", "host=pg port=5432 user=lab dbname=lab sslmode=disable connect_timeout=3 application_name="+appName+" password="+password)
	if err != nil {
		t.Fatal("lab billing connection failed")
	}
	defer db.Close()
	var user, raceUser, account int64
	err = db.QueryRowContext(ctx, `
		SELECT u.id, v.id, g.account_id FROM api_keys k
		JOIN api_keys r ON r.group_id=k.group_id AND r.id=$2
		JOIN users u ON u.id=k.user_id JOIN users v ON v.id=r.user_id
		JOIN account_groups g ON g.group_id=k.group_id
		JOIN accounts a ON a.id=g.account_id
		WHERE k.id=$1 AND u.id<>v.id AND u.email ~ '^lab-a09-[0-9a-f]{16}-1@lab[.]invalid$'
		  AND v.email=replace(u.email,'-1@','-2@') AND a.type='apikey'
		  AND a.credentials->>'base_url'='http://mock:9000'
		  AND v.balance=1000 AND u.balance=999.988
		  AND NOT EXISTS (SELECT 1 FROM usage_billing_dedup WHERE api_key_id=$2)
		  AND NOT EXISTS (SELECT 1 FROM usage_billing_dedup_archive WHERE api_key_id=$2)
	`, keyID, raceID).Scan(&user, &raceUser, &account)
	if err != nil {
		t.Fatal("lab billing users, balances or account not verified")
	}

	repo := NewUsageBillingRepository(nil, db)
	cmd := recoverLabA09Command(t, ctx, db, user, keyID, account, marker)
	outcomes, err := repo.ApplyBatch(ctx, []*service.UsageBillingCommand{&cmd})
	if err != nil || len(outcomes) != 1 || outcomes[0].Err != nil || outcomes[0].Result == nil || outcomes[0].Result.Applied {
		t.Fatal("matching cross-process settlement replay applied or rejected")
	}
	// A different payload with the same key must not silently count as a replay.
	conflict := cmd
	conflict.RequestFingerprint = ""
	conflict.RequestPayloadHash = service.HashUsageRequestPayload([]byte("other lab payload"))
	outcomes, err = repo.ApplyBatch(ctx, []*service.UsageBillingCommand{&conflict})
	if err != nil || len(outcomes) != 1 || outcomes[0].Err != service.ErrUsageBillingRequestConflict {
		t.Fatal("changed fingerprint failed to conflict")
	}
	t.Log("billing_replay applied=0 matched=1")
	t.Logf("billing_request_id=%s", cmd.RequestID)

	cmd.RequestID = "lab-race-" + run
	cmd.UserID, cmd.APIKeyID = raceUser, raceID
	cmd.RequestFingerprint = ""
	cmd.RequestPayloadHash = service.HashUsageRequestPayload([]byte(cmd.RequestID))
	cmd.Normalize()
	raceLabA09(t, ctx, db, repo, cmd, appName)
}

// Recompute the fingerprint from the original mock marker and persisted usage.
// Copying the fingerprint from the dedup table would miss payload mistakes.
func recoverLabA09Command(t *testing.T, ctx context.Context, db *sql.DB, user, key, account int64, marker string) service.UsageBillingCommand {
	t.Helper()
	rows, err := db.QueryContext(ctx, `
		SELECT l.request_id, l.model, coalesce(l.service_tier,''), coalesce(l.reasoning_effort,''),
		       l.billing_type, l.input_tokens, l.output_tokens, l.cache_creation_tokens,
		       l.cache_read_tokens, l.image_count, l.actual_cost, d.request_fingerprint
		  FROM usage_logs l JOIN usage_billing_dedup d USING (api_key_id,request_id)
		 WHERE l.user_id=$1 AND l.api_key_id=$2 AND l.account_id=$3
		   AND l.subscription_id IS NULL AND l.billing_type=0 AND l.actual_cost=0.0012
	`, user, key, account)
	if err != nil {
		t.Fatal("billing rows unavailable")
	}
	defer rows.Close()
	payload := fmt.Sprintf(`{"model":"gpt-5.4-mini","input":[{"role":"user","content":"labid_%s"}],"stream":false,"store":false}`, marker)
	var selected service.UsageBillingCommand
	total, matches := 0, 0
	for rows.Next() {
		cmd := service.UsageBillingCommand{
			UserID: user, APIKeyID: key, AccountID: account, AccountType: "apikey",
			RequestPayloadHash: service.HashUsageRequestPayload([]byte(payload)),
		}
		var stored string
		if err := rows.Scan(&cmd.RequestID, &cmd.Model, &cmd.ServiceTier, &cmd.ReasoningEffort,
			&cmd.BillingType, &cmd.InputTokens, &cmd.OutputTokens, &cmd.CacheCreationTokens,
			&cmd.CacheReadTokens, &cmd.ImageCount, &cmd.BalanceCost, &stored); err != nil {
			t.Fatal("invalid billing row")
		}
		total++
		cmd.Normalize()
		if stored == cmd.RequestFingerprint {
			matches++
			selected = cmd
		}
	}
	if rows.Err() != nil || total != 10 || matches != 1 || !regexp.MustCompile("^client:[0-9a-f-]{36}$").MatchString(selected.RequestID) {
		t.Fatal("could not uniquely reconstruct A settlement from its independent payload")
	}
	return selected
}

func raceLabA09(t *testing.T, ctx context.Context, db *sql.DB, repo service.UsageBillingBatchRepository, cmd service.UsageBillingCommand, appName string) {
	t.Helper()
	// Hold the synthetic user's balance row. The first transaction must block
	// updating that balance. The second must overlap the uncommitted claim.
	lock, err := db.BeginTx(ctx, nil)
	if err != nil {
		t.Fatal("cannot start lab barrier")
	}
	defer lock.Rollback()
	var id int64
	if err := lock.QueryRowContext(ctx, "SELECT id FROM users WHERE id=$1 FOR UPDATE", cmd.UserID).Scan(&id); err != nil || id != cmd.UserID {
		t.Fatal("cannot hold lab balance")
	}
	results := make(chan int, 2)
	for range 2 {
		go func(copy service.UsageBillingCommand) {
			outcomes, err := repo.ApplyBatch(ctx, []*service.UsageBillingCommand{&copy})
			if err != nil || len(outcomes) != 1 || outcomes[0].Err != nil || outcomes[0].Result == nil {
				results <- -1
			} else if outcomes[0].Result.Applied {
				results <- 1
			} else {
				results <- 0
			}
		}(cmd)
	}
	deadline := time.Now().Add(8 * time.Second)
	for {
		var updates, inserts int
		err := db.QueryRowContext(ctx, `
			SELECT count(*) FILTER (WHERE query LIKE '%UPDATE users%'),
			       count(*) FILTER (WHERE query LIKE '%INSERT INTO usage_billing_dedup%')
			  FROM pg_stat_activity
			 WHERE application_name=$1 AND pid<>pg_backend_pid()
			   AND state='active' AND wait_event_type='Lock' AND cardinality(pg_blocking_pids(pid))>0
		`, appName).Scan(&updates, &inserts)
		if err != nil || time.Now().After(deadline) {
			t.Fatal("no verified concurrent settlement window")
		}
		if updates == 1 && inserts == 1 {
			break
		}
		time.Sleep(20 * time.Millisecond)
	}
	if err := lock.Rollback(); err != nil {
		t.Fatal("cannot release lab barrier")
	}
	applied := 0
	for range 2 {
		select {
		case result := <-results:
			if result < 0 {
				t.Fatal("concurrent billing error")
			}
			applied += result
		case <-ctx.Done():
			t.Fatal("concurrent billing deadline")
		}
	}
	if applied != 1 {
		t.Fatal("concurrent settlement did not apply exactly once")
	}
	t.Logf("billing_concurrent submissions=2 applied=%d blocked=2", applied)
}
