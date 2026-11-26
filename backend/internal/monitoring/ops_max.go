package monitoring

import (
	"math"
	"sync"
	"time"

	"github.com/prometheus/client_golang/prometheus"
)

// OpsWindowMax publishes peaks from the current and previous whole minute.
// Gauge handles uniquely identify each bounded series across the three vectors.
type OpsWindowMax struct {
	mu      sync.Mutex
	metrics *OpsMetrics
	now     func() time.Time
	minute  time.Time
	curr    map[prometheus.Gauge]float64
	prev    map[prometheus.Gauge]float64
	seen    map[prometheus.Gauge]struct{}
}

func NewOpsWindowMax(metrics *OpsMetrics, now func() time.Time) *OpsWindowMax {
	if now == nil {
		now = time.Now
	}
	return &OpsWindowMax{
		metrics: metrics, now: now, minute: now().Truncate(time.Minute),
		curr: make(map[prometheus.Gauge]float64), seen: make(map[prometheus.Gauge]struct{}),
	}
}

func (c *OpsWindowMax) ObservePhase(phase, endpointClass string, seconds float64) {
	if c == nil || c.metrics == nil {
		return
	}
	switch phase {
	case "body_read", "wait", "gateway", "upstream", "response", "finish", "headers_end":
		c.observe(c.metrics.RequestPhaseMax, seconds, phase, boundedEndpointClass(endpointClass))
	}
}

func (c *OpsWindowMax) ObserveBodyBytes(endpointClass string, bytes float64) {
	if c != nil && c.metrics != nil {
		c.observe(c.metrics.RequestBodyMax, bytes, boundedEndpointClass(endpointClass))
	}
}

func (c *OpsWindowMax) ObserveFirstContentToken(endpointClass string, seconds float64) {
	if c != nil && c.metrics != nil {
		c.observe(c.metrics.FirstContentTokenMax, seconds, boundedEndpointClass(endpointClass))
	}
}

func (c *OpsWindowMax) observe(vec *prometheus.GaugeVec, v float64, labels ...string) {
	if vec == nil || math.IsNaN(v) || math.IsInf(v, 0) || v < 0 {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	c.roll(c.now().Truncate(time.Minute))
	g := vec.WithLabelValues(labels...)
	c.seen[g] = struct{}{}
	c.curr[g] = max(c.curr[g], v)
	g.Set(max(c.prev[g], c.curr[g]))
}

func (c *OpsWindowMax) Flush() {
	if c == nil {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	c.roll(c.now().Truncate(time.Minute))
}

func (c *OpsWindowMax) roll(minute time.Time) {
	if !minute.After(c.minute) {
		return
	}
	c.prev = nil
	if minute.Sub(c.minute) == time.Minute {
		c.prev = c.curr
	}
	c.curr = make(map[prometheus.Gauge]float64)
	c.minute = minute
	for g := range c.seen {
		g.Set(c.prev[g])
	}
}
