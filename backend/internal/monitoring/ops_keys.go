package monitoring

import "strings"

// OpsPanicKey is shared by the Gin Recovery and Ops entry middleware.
const OpsPanicKey = "sub2api.ops.panic"

// MaskOpsAPIKey is shared by auth observations and the local admin catalog.
func MaskOpsAPIKey(key string) string {
	key = strings.TrimSpace(key)
	if len(key) >= 24 {
		return key[:8] + "…" + key[len(key)-4:]
	}
	if key != "" {
		return "…"
	}
	return ""
}
