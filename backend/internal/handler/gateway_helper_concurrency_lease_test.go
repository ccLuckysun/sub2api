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

func TestConcurrencyLease_NonStreamDrainKeepsGatewayScope(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c, disconnect := newDrainTestContext(t)
		defer disconnect()
		ctx, finish := pkghttputil.WithConcurrencyScope(c.Request.Context())
		defer finish()
		c.Request = c.Request.WithContext(ctx)
		slotCtx, tracker, cleanup := newDrainTestHandler(1800).prepareNonStreamDisconnectDrain(c, nil, false)
		require.NotNil(t, tracker)
		require.Same(t, pkghttputil.ConcurrencyReleaseContext(ctx), pkghttputil.ConcurrencyReleaseContext(slotCtx))
		lose := pkghttputil.ConcurrencyLeaseLoss(slotCtx)
		require.NotNil(t, lose)
		parent := pkghttputil.DetachUpstreamContext(c.Request.Context(), tracker.drain.Timeout)
		upstream, cancel := pkghttputil.NewUpstreamAttemptContext(parent, 0)
		defer cancel()

		releases := 0
		release := wrapReleaseOnDone(slotCtx, func() { releases++ })
		disconnect()
		synctest.Wait()
		require.NoError(t, slotCtx.Err())
		require.NoError(t, upstream.Err())
		lose()
		synctest.Wait()
		require.ErrorIs(t, upstream.Err(), context.Canceled)
		require.Zero(t, releases)

		// Cleanup cancels the detached slot context, but only the outer
		// middleware ends the scope and releases any remaining slots.
		cleanup()
		synctest.Wait()
		require.ErrorIs(t, slotCtx.Err(), context.Canceled)
		require.Zero(t, releases)
		finish()
		synctest.Wait()
		require.Equal(t, 1, releases)
		release()
		require.Equal(t, 1, releases)
	})
}
