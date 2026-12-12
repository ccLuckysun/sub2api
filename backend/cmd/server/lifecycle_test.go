package main

import (
	"context"
	"net/http"
	"testing"
	"testing/synctest"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/lifecycle"
	"github.com/stretchr/testify/require"
)

func TestLifecycleDrainSharesBudget(t *testing.T) {
	for _, slow := range []bool{false, true} {
		synctest.Test(t, func(t *testing.T) {
			check := func(context.Context) error { return nil }
			s := lifecycle.New(time.Second, check, check)
			s.MarkInitialized()
			cfg := config.ServerConfig{PreDrainDelay: 2500 * time.Millisecond, DrainTimeout: 30 * time.Second}
			entered, unblock := make(chan struct{}), make(chan struct{})
			defer close(unblock)
			app := &Application{Server: &http.Server{}, Lifecycle: s, Cleanup: func(context.Context) {
				close(entered)
				if slow {
					<-unblock
				}
			}}
			start := time.Now()
			finished := make(chan bool, 1)
			go func() { finished <- drainApplication(app, cfg) }()
			synctest.Wait()
			require.False(t, s.Ready(context.Background()))
			require.True(t, s.Accepting())
			<-entered
			require.False(t, s.Accepting())
			require.Equal(t, cfg.PreDrainDelay, time.Since(start))
			if slow {
				require.False(t, <-finished)
				require.Equal(t, cfg.DrainTimeout, time.Since(start), "stalled cleanup shares total budget")
			} else {
				require.True(t, <-finished)
			}
		})
	}
}
