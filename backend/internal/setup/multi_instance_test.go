package setup

import (
	"strings"
	"testing"

	"github.com/stretchr/testify/require"
)

func TestMultiInstanceSetupRequiresBothSecrets(t *testing.T) {
	t.Setenv("MULTI_INSTANCE_ENABLED", "true")
	t.Setenv("AUTO_SETUP", "true")
	t.Setenv("DATA_DIR", t.TempDir())
	t.Setenv("JWT_SECRET", "")
	t.Setenv("TOTP_ENCRYPTION_KEY", "")
	cfg := &SetupConfig{}
	require.ErrorContains(t, prepareJWTSecret(cfg), "multi-instance requires JWT_SECRET")
	require.Empty(t, cfg.JWT.Secret)
	t.Setenv("JWT_SECRET", strings.Repeat("x", 32))
	require.ErrorContains(t, prepareJWTSecret(cfg), "multi-instance requires TOTP_ENCRYPTION_KEY")
	require.Empty(t, cfg.JWT.Secret)
	t.Setenv("TOTP_ENCRYPTION_KEY", strings.Repeat("b", 64))
	require.NoError(t, prepareJWTSecret(cfg))
	require.Equal(t, strings.Repeat("x", 32), cfg.JWT.Secret)

	t.Setenv("MULTI_INSTANCE_ENABLED", "false")
	cfg = &SetupConfig{}
	require.NoError(t, prepareJWTSecret(cfg))
	require.Len(t, cfg.JWT.Secret, 64)
}
