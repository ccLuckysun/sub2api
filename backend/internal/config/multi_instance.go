package config

import (
	"encoding/hex"
	"errors"
	"os"
	"strconv"
	"strings"
)

// MultiInstanceEnvironment is also called before setup, when no config file
// may exist yet. In this mode both secrets must be injected explicitly on
// every boot, even when an old data volume contains a generated JWT secret.
func MultiInstanceEnvironment() (bool, error) {
	raw := strings.TrimSpace(os.Getenv("MULTI_INSTANCE_ENABLED"))
	if raw == "" {
		return false, nil
	}
	enabled, err := strconv.ParseBool(raw)
	if err != nil {
		return false, errors.New("MULTI_INSTANCE_ENABLED must be a boolean")
	}
	if !enabled {
		return false, nil
	}
	return true, validateSharedSecrets(os.Getenv("JWT_SECRET"), os.Getenv("TOTP_ENCRYPTION_KEY"))
}

func validateSharedSecrets(jwt, totp string) error {
	if len(strings.TrimSpace(jwt)) < 32 {
		return errors.New("multi-instance requires JWT_SECRET (at least 32 bytes)")
	}
	key, err := hex.DecodeString(strings.TrimSpace(totp))
	if err != nil || len(key) != 32 {
		return errors.New("multi-instance requires TOTP_ENCRYPTION_KEY (64 hex characters)")
	}
	return nil
}
