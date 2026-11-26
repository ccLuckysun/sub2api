package monitoring

import (
	"math"
	"sync"
	"testing"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/testutil"
	"github.com/stretchr/testify/require"
)

func TestOpsWindowMaxRollAndDecay(t *testing.T) {
	m, err := NewOpsMetrics(prometheus.NewRegistry())
	require.NoError(t, err)
	clock := &recorderClock{}
	c := NewOpsWindowMax(m, clock.now)
	phase := m.RequestPhaseMax.WithLabelValues("response", "chat")
	body := m.RequestBodyMax.WithLabelValues("chat")
	token := m.FirstContentTokenMax.WithLabelValues("responses")
	c.ObservePhase("response", "chat", 150)
	c.ObserveBodyBytes("chat", 1024)
	c.ObserveFirstContentToken("responses", 3)
	for _, invalid := range []float64{-1, math.NaN(), math.Inf(1), math.Inf(-1)} {
		c.ObservePhase("response", "chat", invalid)
	}
	require.Equal(t, 150.0, testutil.ToFloat64(phase))
	clock.at(60000)
	c.ObservePhase("response", "chat", 2)
	c.Flush()
	require.Equal(t, 150.0, testutil.ToFloat64(phase))
	require.Equal(t, 1024.0, testutil.ToFloat64(body))
	require.Equal(t, 3.0, testutil.ToFloat64(token))
	clock.at(120000)
	c.Flush()
	require.Equal(t, 2.0, testutil.ToFloat64(phase))
	require.Zero(t, testutil.ToFloat64(body))
	require.Zero(t, testutil.ToFloat64(token))
	clock.at(600000)
	c.Flush()
	require.Zero(t, testutil.ToFloat64(phase))
}

func TestOpsWindowMaxConcurrentAndDisabled(t *testing.T) {
	m, err := NewOpsMetrics(prometheus.NewRegistry())
	require.NoError(t, err)
	clock := &recorderClock{}
	c := NewOpsWindowMax(m, clock.now)
	var wg sync.WaitGroup
	for n := 0; n <= 150; n++ {
		wg.Add(1)
		go func(v float64) {
			defer wg.Done()
			c.ObservePhase("response", "images", v)
			c.Flush()
		}(float64(n))
	}
	wg.Wait()
	require.Equal(t, 150.0, testutil.ToFloat64(m.RequestPhaseMax.WithLabelValues("response", "images")))
	for _, disabled := range []*OpsWindowMax{nil, NewOpsWindowMax(nil, nil)} {
		disabled.ObservePhase("wait", "other", 2)
		disabled.ObserveBodyBytes("chat", 5)
		disabled.ObserveFirstContentToken("images", 1)
		disabled.Flush()
	}
}

func TestOpsWindowMaxRuntimeIdleFlush(t *testing.T) {
	m, err := NewOpsMetrics(prometheus.NewRegistry())
	require.NoError(t, err)
	r := NewOpsRuntime(m)
	require.NotNil(t, r.WindowMax)
	clock := &recorderClock{}
	r.WindowMax = NewOpsWindowMax(m, clock.now)
	r.WindowMax.ObserveBodyBytes("responses", 12)
	ticks := make(chan time.Time)
	r.ticker = func() (<-chan time.Time, func()) { return ticks, func() {} }
	r.Start()
	t.Cleanup(r.Stop)
	clock.at(120000)
	ticks <- clock.now()
	require.Eventually(t, func() bool {
		return testutil.ToFloat64(m.RequestBodyMax.WithLabelValues("responses")) == 0
	}, time.Second, time.Millisecond)
}

func TestOpsWindowMaxRecorderPhases(t *testing.T) {
	h := newRecorderHarness(t)
	ctx := WithOpsWindowMax(nil, NewOpsWindowMax(h.m, h.clock.now))
	_, r := beginGatewayRequestAt(ctx, "/v1/embeddings", h.m, h.clock.now)
	a := r.StartAttempt("account")
	a.Sent()
	h.clock.at(2000)
	a.NoteHeaders(200)
	a.UseResponse()
	h.clock.at(3000)
	a.NoteFirstByte()
	h.clock.at(152000)
	a.BodyDone(nil)
	a.Done("success", "", FailureEvidence{})
	r.Finalize(FinalizeInput{Status: 200})
	require.Equal(t, 150.0, testutil.ToFloat64(h.m.RequestPhaseMax.WithLabelValues("response", "embeddings")))
	require.Equal(t, 3.0, testutil.ToFloat64(h.m.RequestPhaseMax.WithLabelValues("headers_end", "embeddings")))
}
