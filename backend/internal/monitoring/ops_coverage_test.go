package monitoring

import (
	"sync"
	"testing"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/testutil"
	"github.com/stretchr/testify/require"
)

func TestCoverageSettlementAndLeakExpiry(t *testing.T) {
	m, err := NewOpsMetrics(prometheus.NewRegistry())
	require.NoError(t, err)
	clock := &recorderClock{}
	c := NewOpsCoverage(m.Coverage, clock.now)
	all := CoverageSample{Request: true, Account: true, Bytes: true, User: true, BodyBytes: true}
	check := func(want float64) {
		t.Helper()
		checkCoverageRatios(t, m, want)
	}
	check(-1)
	short, long, leaked := c.Entry(), c.Entry(), c.Entry()
	other := NewOpsCoverage(nil, clock.now)
	other.Complete(short, all)
	c.Complete(nil, all)
	clock.at(200000)
	c.Flush()
	check(-1)
	c.Complete(short, all)
	check(1)
	clock.at(500000)
	c.Complete(long, all)
	require.EqualValues(t, 2, c.buckets[0].entry)
	check(1)
	c.Complete(long, CoverageSample{})
	check(1)
	c.Add(all)
	clock.at(600000)
	c.Flush()
	check(.5) // The minute-eight settlement and the newly evicted leak.
	c.Complete(leaked, all)
	c.Flush()
	check(.5)
	clock.at(1200000)
	c.Flush()
	check(-1)
}

func TestCoverageConcurrentEntryCompleteFlush(t *testing.T) {
	now := time.Unix(0, 0)
	m, err := NewOpsMetrics(prometheus.NewRegistry())
	require.NoError(t, err)
	c := NewOpsCoverage(m.Coverage, func() time.Time { return now })
	var wg sync.WaitGroup
	for i := 0; i < 64; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			token := c.Entry()
			c.Complete(token, CoverageSample{Request: true, BodyBytes: true})
			c.Complete(token, CoverageSample{})
			c.Add(CoverageSample{Bytes: true})
			c.Flush()
		}()
	}
	wg.Wait()
	require.Equal(t, coverageCounts{entry: 128, request: 64, bytes: 64, bodyBytes: 64}, c.buckets[0])
	require.Equal(t, .5, testutil.ToFloat64(m.Coverage.WithLabelValues("body_bytes")))
	var disabled *OpsCoverage
	require.Nil(t, disabled.Entry())
	disabled.Complete(nil, CoverageSample{})
	disabled.Add(CoverageSample{})
	disabled.Flush()
}

func TestCoverageMinutePeerDoesNotExtendEarlierDeadline(t *testing.T) {
	start := time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)
	now := start
	m, err := NewOpsMetrics(prometheus.NewRegistry())
	require.NoError(t, err)
	c := NewOpsCoverage(m.Coverage, func() time.Time { return now })
	all := CoverageSample{Request: true, Account: true, Bytes: true, User: true, BodyBytes: true}
	t1 := c.Entry()
	now = start.Add(59 * time.Second)
	t2 := c.Entry()

	now = start.Add(10*time.Minute + 30*time.Second)
	c.Flush()
	checkCoverageRatios(t, m, 0)
	c.Complete(t1, all)
	checkCoverageRatios(t, m, 0)
	now = start.Add(10*time.Minute + 58*time.Second)
	c.Complete(t2, all)
	checkCoverageRatios(t, m, .5)
}

func TestCoverageSameSecondPeerDoesNotExtendEarlierDeadline(t *testing.T) {
	start := time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)
	now := start
	m, err := NewOpsMetrics(prometheus.NewRegistry())
	require.NoError(t, err)
	c := NewOpsCoverage(m.Coverage, func() time.Time { return now })
	all := CoverageSample{Request: true, Account: true, Bytes: true, User: true, BodyBytes: true}
	t1 := c.Entry()
	now = start.Add(900 * time.Millisecond)
	t2 := c.Entry()

	now = start.Add(10*time.Minute + 500*time.Millisecond)
	c.Complete(t1, all)
	checkCoverageRatios(t, m, 0)
	c.Complete(t1, all) // A duplicate must leave the later peer inflight.
	now = start.Add(10*time.Minute + 800*time.Millisecond)
	c.Complete(t2, all)
	checkCoverageRatios(t, m, .5)
}

func checkCoverageRatios(t *testing.T, m *OpsMetrics, want float64) {
	t.Helper()
	for _, kind := range []string{"request", "account", "bytes", "user", "body_bytes"} {
		require.Equal(t, want, testutil.ToFloat64(m.Coverage.WithLabelValues(kind)), kind)
	}
}

func TestCoverageEntryCompleteAllocations(t *testing.T) {
	m, err := NewOpsMetrics(prometheus.NewRegistry())
	require.NoError(t, err)
	c := NewOpsCoverage(m.Coverage, new(recorderClock).now)
	require.Zero(t, testing.AllocsPerRun(100, func() {
		c.Complete(c.Entry(), CoverageSample{Bytes: true})
	}))
}

func TestCoverageLateMinuteEntryGetsFullGrace(t *testing.T) {
	start := time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)
	for _, settle := range []bool{true, false} {
		m, err := NewOpsMetrics(prometheus.NewRegistry())
		require.NoError(t, err)
		now := start
		c := NewOpsCoverage(m.Coverage, func() time.Time { return now })
		ratio := func() float64 { return testutil.ToFloat64(m.Coverage.WithLabelValues("request")) }
		now = start.Add(59*time.Second + 900*time.Millisecond)
		token := c.Entry()
		now = start.Add(10 * time.Minute)
		c.Flush()
		require.Equal(t, -1.0, ratio())
		if settle {
			now = now.Add(time.Second)
			c.Complete(token, CoverageSample{Request: true})
		}
		want := -1.0
		if settle {
			want = 1
		}
		for _, offset := range []time.Duration{58 * time.Second, 59*time.Second + 899*time.Millisecond} {
			now = start.Add(10*time.Minute + offset)
			c.Flush()
			require.Equal(t, want, ratio())
		}
		now = start.Add(11 * time.Minute)
		c.Flush()
		if settle {
			require.Equal(t, -1.0, ratio())
		} else {
			require.Equal(t, 0.0, ratio())
			c.Complete(token, CoverageSample{Request: true})
			require.Equal(t, 0.0, ratio())
		}
	}
}
