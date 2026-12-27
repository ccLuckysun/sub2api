package monitoring

import (
	"io"
	"strings"
	"testing"

	"github.com/stretchr/testify/require"
)

func TestOpsProjectionTerminalEvidence(t *testing.T) {
	for _, terminal := range []string{"completed", "client_abort_during_response", "upstream_read_timeout", "stream_error", "unknown"} {
		t.Run(terminal, func(t *testing.T) {
			h := newRecorderHarness(t)
			var sample OpsSample
			h.r.sampleSink = sampleSinkFunc(func(s OpsSample) bool { sample = s; return true })
			h.body()
			a := h.send()
			body := ObserveResponseBody(h.r, a, a.candidate, io.NopCloser(strings.NewReader("")))
			h.response(a, 200, true)
			switch terminal {
			case "completed":
				h.r.MarkResponseComplete()
			case "client_abort_during_response":
				h.r.MarkResponseComplete()
				h.r.MarkClientAbort("response")
			case "upstream_read_timeout":
				h.r.MarkResponseReadError()
				h.r.MarkFailure("timeout", "", FailureEvidence{Stage: "body", TransportKind: "timeout"})
			case "stream_error":
				h.r.MarkStreamFailure(ClassifyStreamFailure(0, 0, ""))
			case "unknown":
				_, err := body.Read(make([]byte, 1))
				require.ErrorIs(t, err, io.EOF)
			}
			require.NoError(t, body.Close())
			h.end(a, "success", "", FailureEvidence{}, true)
			h.r.Finalize(FinalizeInput{Status: 200})
			require.Equal(t, terminal, sample.Projection.Terminal)
			require.Equal(t, terminal == "completed" || terminal == "client_abort_during_response", *sample.Projection.StreamTerminalFrameSeen)
			require.Equal(t, terminal == "unknown", *sample.Projection.StreamEOFSeen, "protocol completion is not raw EOF")
			require.Equal(t, "http", sample.Projection.Protocol)
		})
	}
}

func TestOpsProjectionRetrySnapshot(t *testing.T) {
	h := newRecorderHarness(t)
	var sample OpsSample
	h.r.sampleSink = sampleSinkFunc(func(s OpsSample) bool { sample = s; return true })
	h.r.MergeMeta(OpsRequestMeta{AccountID: 41})
	a := h.send()
	h.r.BeginResponse(a.candidate)
	h.r.MarkResponseComplete()
	a.Done("upstream_error", "unknown", FailureEvidence{})
	h.r.MarkSwitch()
	h.r.MarkCooldown()
	h.r.MergeMeta(OpsRequestMeta{AccountID: 42})
	b := h.r.StartAttempt("")
	b.Sent()
	b.Done("success", "", FailureEvidence{})
	h.r.Finalize(FinalizeInput{Status: 200})
	h.r.MarkSwitch()
	require.Equal(t, "unknown", sample.Projection.Terminal)
	require.Nil(t, sample.Projection.StreamEOFSeen)
	require.Nil(t, sample.Projection.StreamTerminalFrameSeen)
	require.EqualValues(t, 41, sample.Projection.InitialAccountID)
	require.EqualValues(t, 42, *sample.AccountID)
	require.Equal(t, 1, sample.Projection.AccountSwitches)
	require.True(t, sample.Projection.CooldownTriggered)
	require.Equal(t, 2, *sample.AttemptCount)
}
