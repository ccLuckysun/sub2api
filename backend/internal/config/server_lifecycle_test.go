package config

import (
	"testing"
	"time"

	"github.com/stretchr/testify/require"
)

func TestLifecycleServerSettings(t *testing.T) {
	resetViperWithJWTSecret(t)
	t.Setenv("SERVER_READY_TIMEOUT", "")
	t.Setenv("SERVER_DRAIN_TIMEOUT", "")
	t.Setenv("SERVER_PRE_DRAIN_DELAY", "")
	cfg, err := Load()
	require.NoError(t, err)
	require.Equal(t, 30*time.Second, cfg.Server.DrainTimeout)
	require.Equal(t, 2500*time.Millisecond, cfg.Server.PreDrainDelay)
	require.Equal(t, 750*time.Millisecond, cfg.Server.ReadyTimeout)

	resetViperWithJWTSecret(t)
	t.Setenv("SERVER_READY_TIMEOUT", "120ms")
	t.Setenv("SERVER_DRAIN_TIMEOUT", "12s")
	t.Setenv("SERVER_PRE_DRAIN_DELAY", "0s")
	cfg, err = Load()
	require.NoError(t, err)
	require.Equal(t, 120*time.Millisecond, cfg.Server.ReadyTimeout)
	require.Equal(t, 12*time.Second, cfg.Server.DrainTimeout)
	require.Zero(t, cfg.Server.PreDrainDelay)

	cfg.Server.DrainTimeout = 0
	require.ErrorContains(t, cfg.Validate(), "server.drain_timeout")
	cfg.Server.DrainTimeout = time.Second
	for _, bad := range []time.Duration{-time.Second, time.Second, 2 * time.Second} {
		cfg.Server.PreDrainDelay = bad
		require.ErrorContains(t, cfg.Validate(), "server.pre_drain_delay")
	}
	cfg.Server.PreDrainDelay = 0
	cfg.Server.ReadyTimeout = 0
	require.ErrorContains(t, cfg.Validate(), "server.ready_timeout")
}
