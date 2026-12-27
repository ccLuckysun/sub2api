package config

import (
	"os"
	"strings"
)

// OpsProjectionConfig is intentionally env-only. Do not fall back to JWT,
// admin keys, or a config file when a Secret is removed.
type OpsProjectionConfig struct {
	Token string `json:"-" yaml:"-"`
	Salt  string `json:"-" yaml:"-"`
}

func LoadOpsProjection() OpsProjectionConfig {
	token := strings.TrimSpace(os.Getenv("SUB2API_OPS_PROJECTION_TOKEN"))
	salt := strings.TrimSpace(os.Getenv("SUB2API_OPS_PROJECTION_SALT"))
	if len(salt) < 16 || salt == token || token == "" {
		salt = ""
	}
	return OpsProjectionConfig{Token: token, Salt: salt}
}
