package config

import (
	"crypto/rand"
	"encoding/json"
	"testing"

	"github.com/stretchr/testify/require"
)

func TestOpsProjectionSecrets(t *testing.T) {
	token, salt := rand.Text(), rand.Text()
	t.Setenv("JWT_SECRET", rand.Text())
	t.Setenv("SUB2API_OPS_PROJECTION_TOKEN", "  ")
	t.Setenv("SUB2API_OPS_PROJECTION_SALT", salt)
	require.True(t, LoadOpsProjection() == (OpsProjectionConfig{}))
	t.Setenv("SUB2API_OPS_PROJECTION_TOKEN", token)
	cfg := LoadOpsProjection()
	require.True(t, cfg.Token == token && cfg.Salt == salt)
	b, err := json.Marshal(cfg)
	require.NoError(t, err)
	require.True(t, string(b) == "{}")
	for _, bad := range []string{"", "   ", "short", token} {
		t.Setenv("SUB2API_OPS_PROJECTION_SALT", bad)
		require.True(t, LoadOpsProjection().Salt == "")
	}
}
