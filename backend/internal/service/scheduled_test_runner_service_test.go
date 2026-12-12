package service

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/stretchr/testify/require"
)

type scheduledClaimStub struct {
	ScheduledTestPlanRepository
	claim func(context.Context, *ScheduledTestPlan, time.Time) (bool, error)
}

func (s scheduledClaimStub) ClaimDue(ctx context.Context, p *ScheduledTestPlan, next time.Time) (bool, error) {
	return s.claim(ctx, p, next)
}

func TestScheduledTestRunnerClaimsBeforeSending(t *testing.T) {
	for _, outcome := range []string{"lost", "uncertain", "shutdown"} {
		t.Run(outcome, func(t *testing.T) {
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			due := time.Now().Add(-time.Minute).Truncate(time.Minute)
			plan := &ScheduledTestPlan{ID: 1, Enabled: true, NextRunAt: &due, CronExpression: "* * * * *"}
			calls := 0
			repo := scheduledClaimStub{claim: func(attempt context.Context, p *ScheduledTestPlan, next time.Time) (bool, error) {
				calls++
				require.Same(t, plan, p)
				require.True(t, next.After(due))
				require.Equal(t, next.Truncate(time.Minute), next)
				deadline, bounded := attempt.Deadline()
				require.True(t, bounded)
				require.LessOrEqual(t, time.Until(deadline), scheduledTestClaimTimeout)
				switch outcome {
				case "shutdown":
					cancel()
					return true, nil
				case "uncertain":
					return false, errors.New("commit outcome unavailable")
				default:
					return false, nil
				}
			}}
			// A fallthrough to the side effect would invoke a nil account service.
			runner := NewScheduledTestRunnerService(repo, nil, nil, nil, nil)
			runner.runOnePlan(ctx, plan)
			require.Equal(t, 1, calls)
		})
	}
}

func TestScheduledTestRunnerRejectsInactivePlan(t *testing.T) {
	runner := new(ScheduledTestRunnerService)
	now := time.Now()
	for _, plan := range []*ScheduledTestPlan{nil, {NextRunAt: &now}, {Enabled: true}, {Enabled: true, NextRunAt: &now, CronExpression: "invalid"}} {
		runner.runOnePlan(t.Context(), plan)
	}
}
