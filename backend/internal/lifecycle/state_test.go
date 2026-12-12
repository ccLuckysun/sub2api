package lifecycle

import (
	"context"
	"testing"
	"testing/synctest"
	"time"

	"github.com/stretchr/testify/require"
)

func TestLifecycleReadinessDeadline(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		const limit = 750 * time.Millisecond
		healthy := func(context.Context) error {
			time.Sleep(500 * time.Millisecond)
			return nil
		}
		s := New(limit, healthy, healthy)
		require.False(t, s.Ready(t.Context()))
		require.False(t, s.Accepting())
		s.MarkInitialized()
		start := time.Now()
		require.True(t, s.Ready(t.Context()))
		require.Equal(t, 500*time.Millisecond, time.Since(start), "pings must overlap")

		unblock := make(chan struct{})
		defer close(unblock)
		s = New(limit, healthy, func(context.Context) error {
			<-unblock // Simulate a transport ignoring its context deadline.
			return nil
		})
		s.MarkInitialized()
		start = time.Now()
		require.False(t, s.Ready(t.Context()))
		require.Equal(t, limit, time.Since(start))
	})
}

func TestLifecycleWithdrawalDuringProbe(t *testing.T) {
	entered, release := make(chan struct{}), make(chan struct{})
	check := func(context.Context) error { return nil }
	s := New(time.Second, func(context.Context) error {
		close(entered)
		<-release
		return nil
	}, check)
	s.MarkInitialized()
	result := make(chan bool, 1)
	go func() { result <- s.Ready(context.Background()) }()
	<-entered
	s.Withdraw()
	close(release)
	require.False(t, <-result)
	require.True(t, s.Accepting())
	s.StopAdmission()
	s.MarkInitialized()
	require.False(t, s.Accepting())
	require.False(t, s.Ready(t.Context()))
}
