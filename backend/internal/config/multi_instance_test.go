package config

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/stretchr/testify/require"
)

func TestMultiInstanceSecretsPrecedeAllFallbacks(t *testing.T) {
	for _, tc := range []struct{ name, key, value string }{
		{"missing JWT", "JWT_SECRET", ""},
		{"short JWT", "JWT_SECRET", "too-short"},
		{"blank JWT", "JWT_SECRET", strings.Repeat(" ", 40)},
		{"missing TOTP", "TOTP_ENCRYPTION_KEY", ""},
		{"invalid TOTP", "TOTP_ENCRYPTION_KEY", strings.Repeat("!", 64)},
		{"short TOTP", "TOTP_ENCRYPTION_KEY", strings.Repeat("a", 62)},
		{"invalid switch", "MULTI_INSTANCE_ENABLED", "invalid"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			resetViperWithJWTSecret(t)
			t.Setenv("SKIP_SETUP", "true")
			t.Setenv("MULTI_INSTANCE_ENABLED", "true")
			t.Setenv("TOTP_ENCRYPTION_KEY", strings.Repeat("b", 64))
			// A previous single-instance installation can leave a generated
			// secret in config.yaml. An omitted env must still fail closed.
			file := filepath.Join(t.TempDir(), "config.yaml")
			old := "jwt:\n  secret: " + strings.Repeat("a", 64) + "\ntotp:\n  encryption_key: " + strings.Repeat("c", 64)
			require.NoError(t, os.WriteFile(file, []byte(old), 0600))
			t.Setenv("CONFIG_FILE", file)
			t.Setenv(tc.key, tc.value)
			for _, load := range []func() (*Config, error){LoadForBootstrap, Load} {
				cfg, err := load()
				require.ErrorContains(t, err, tc.key)
				require.Nil(t, cfg)
				if tc.value != "" {
					require.NotContains(t, err.Error(), tc.value)
				}
			}
		})
	}
}

func TestMultiInstanceExplicitAndSingleBootstrap(t *testing.T) {
	for _, mode := range []string{"true", "false", ""} {
		t.Run(mode, func(t *testing.T) {
			resetViperWithJWTSecret(t)
			t.Setenv("MULTI_INSTANCE_ENABLED", mode)
			t.Setenv("JWT_SECRET", "")
			t.Setenv("TOTP_ENCRYPTION_KEY", "")
			if mode == "true" {
				t.Setenv("JWT_SECRET", strings.Repeat("x", 32))
				t.Setenv("TOTP_ENCRYPTION_KEY", strings.Repeat("b", 64))
			}
			cfg, err := LoadForBootstrap()
			require.NoError(t, err)
			require.Equal(t, mode == "true", cfg.MultiInstanceEnabled)
			require.Equal(t, mode == "true", cfg.Totp.EncryptionKeyConfigured)
			require.Len(t, cfg.Totp.EncryptionKey, 64)
			if mode == "true" {
				require.Equal(t, os.Getenv("JWT_SECRET"), cfg.JWT.Secret)
				require.Equal(t, os.Getenv("TOTP_ENCRYPTION_KEY"), cfg.Totp.EncryptionKey)
			} else {
				require.Empty(t, cfg.JWT.Secret)
			}
		})
	}
}
