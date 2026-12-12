//go:build unit

package handler

import (
	"context"
	"testing"
	"testing/synctest"

	pkghttputil "github.com/Wei-Shaw/sub2api/internal/pkg/httputil"
	"github.com/stretchr/testify/require"
)

func TestConcurrencyLease_GatewayDrainsBeforeFallbackRelease(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		client, disconnect := context.WithCancel(context.Background())
		ctx, finish := pkghttputil.WithConcurrencyScope(client)
		defer finish()
		releases := 0
		release := wrapReleaseOnDone(ctx, func() { releases++ })
		disconnect()
		synctest.Wait()
		require.Zero(t, releases, "client disconnect is not the end of billing drain")
		finish()
		synctest.Wait()
		require.Equal(t, 1, releases, "fallback on handler exit")
		release()
		release()
		require.Equal(t, 1, releases, "late explicit release is idempotent")
	})
}
