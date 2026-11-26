package monitoring

import (
	"log/slog"
	"sync"
	"time"

	"github.com/prometheus/client_golang/prometheus"
)

// CoverageSample describes the observations available when a request completes.
type CoverageSample struct{ Request, Account, Bytes, User, BodyBytes bool }

type coverageCounts struct{ inflight, entry, request, account, bytes, user, bodyBytes uint64 }

// CoverageToken binds a completion to its entry time and accumulator. Its
// completion flag is protected by the owner's mutex, making Complete idempotent.
type CoverageToken struct {
	owner     *OpsCoverage
	enteredAt time.Time
	second    time.Time
	completed bool
}

const coverageWindow = 10 * time.Minute
const coverageWindowSeconds = int(coverageWindow / time.Second)

// OpsCoverage attributes settled observations to their entry second. Overdue
// requests enter the denominator on late completion or bucket eviction.
type OpsCoverage struct {
	mu sync.Mutex
	// The extra slot retains the partially elapsed oldest second. Its latest
	// entry sets the earliest instant at which the whole slot may expire.
	buckets [coverageWindowSeconds + 1]coverageCounts
	expires [coverageWindowSeconds + 1]time.Time
	current int
	second  time.Time
	minute  time.Time // Minute of the last roll observed by the runtime.
	now     func() time.Time
	gauges  [len(coverageKinds)]prometheus.Gauge
}

var coverageKinds = [...]string{"request", "account", "bytes", "user", "body_bytes"}

// NewOpsCoverage accepts an injectable clock; nil uses time.Now.
func NewOpsCoverage(gauge *prometheus.GaugeVec, now func() time.Time) *OpsCoverage {
	if now == nil {
		now = time.Now
	}
	second := now().Truncate(time.Second)
	c := &OpsCoverage{second: second, minute: second.Truncate(time.Minute), now: now}
	if gauge != nil {
		for i, kind := range coverageKinds {
			c.gauges[i] = gauge.WithLabelValues(kind)
		}
	}
	return c
}

// Entry reserves an inflight count until settlement or expiry.
func (c *OpsCoverage) Entry() *CoverageToken {
	if c == nil {
		return nil
	}
	token := c.entry()
	return &token
}

// Returning the token by value lets a recorder keep it in its own allocation.
func (c *OpsCoverage) entry() CoverageToken {
	if c == nil {
		return CoverageToken{}
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	now := c.now()
	c.recordEntryTime(now)
	c.buckets[c.current].inflight++
	return CoverageToken{owner: c, enteredAt: now, second: c.second}
}

func (c *OpsCoverage) recordEntryTime(now time.Time) {
	c.roll(now)
	deadline := now.Add(coverageWindow)
	if deadline.After(c.expires[c.current]) {
		c.expires[c.current] = deadline
	}
}

// Complete credits a timely sample to its entry second. Duplicate, nil, or
// foreign tokens cannot increment numerators.
func (c *OpsCoverage) Complete(token *CoverageToken, sample CoverageSample) {
	if c == nil || token == nil || token.owner != c {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	now := c.now()
	c.roll(now)
	if token.completed {
		return
	}
	token.completed = true
	age := int(c.second.Sub(token.second) / time.Second)
	if age < 0 || age >= len(c.buckets) {
		slog.Debug("ops: coverage completion after bucket expiry")
		return
	}
	slot := (c.current + len(c.buckets) - age) % len(c.buckets)
	bucket := &c.buckets[slot]
	if bucket.inflight == 0 {
		return // The oldest slot has already reached its deadline.
	}
	bucket.inflight--
	if !now.Before(token.enteredAt.Add(coverageWindow)) {
		// A later peer may still be keeping this second's slot alive.
		c.buckets[c.current].entry++
		c.publishLocked()
		return
	}
	addCoverageSample(bucket, sample)
	c.publishLocked()
}

// Add is a compatibility helper for an entry and completion at the same instant.
// Gateway lifecycle instrumentation must use Entry at Begin and Complete at
// Finalize instead, so overdue requests can be charged on expiry.
func (c *OpsCoverage) Add(sample CoverageSample) {
	if c == nil {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	c.recordEntryTime(c.now())
	addCoverageSample(&c.buckets[c.current], sample)
	c.publishLocked()
}

func addCoverageSample(counts *coverageCounts, sample CoverageSample) {
	counts.entry++
	if sample.BodyBytes {
		counts.bodyBytes++
	}
	if sample.Request {
		counts.request++
	}
	if sample.Account {
		counts.account++
	}
	if sample.Bytes {
		counts.bytes++
	}
	if sample.User {
		counts.user++
	}
}

// Flush expires old slots even during idle periods.
func (c *OpsCoverage) Flush() {
	if c == nil {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	c.roll(c.now())
}

func (c *OpsCoverage) roll(now time.Time) {
	sec := now.Truncate(time.Second)
	if sec.Before(c.second) {
		return
	}
	steps := min(int(sec.Sub(c.second)/time.Second), len(c.buckets))
	var leaked uint64
	evict := func(slot int) {
		leaked += c.buckets[slot].inflight
		c.buckets[slot] = coverageCounts{}
		c.expires[slot] = time.Time{}
	}
	for i := 0; i < steps; i++ {
		c.current = (c.current + 1) % len(c.buckets)
		evict(c.current)
	}
	if steps > 0 {
		c.second = sec
		c.minute = sec.Truncate(time.Minute)
	}
	oldest := (c.current + 1) % len(c.buckets)
	if c.buckets[oldest] != (coverageCounts{}) && !now.Before(c.expires[oldest]) {
		evict(oldest)
	} else if steps == 0 {
		return
	}
	c.buckets[c.current].entry += leaked
	c.publishLocked()
}

func (c *OpsCoverage) publishLocked() {
	var total coverageCounts
	for _, b := range &c.buckets {
		total.entry += b.entry
		total.request += b.request
		total.account += b.account
		total.bytes += b.bytes
		total.user += b.user
		total.bodyBytes += b.bodyBytes
	}
	c.publish(total)
}

func (c *OpsCoverage) publish(counts coverageCounts) {
	if c.gauges[0] == nil {
		return
	}
	for i, n := range [...]uint64{counts.request, counts.account, counts.bytes, counts.user, counts.bodyBytes} {
		ratio := -1.0
		switch {
		case counts.entry > 0:
			ratio = float64(n) / float64(counts.entry)
		case n > 0:
			slog.Warn("ops: coverage numerator without entry", "kind", coverageKinds[i])
			ratio = 1
		}
		if ratio > 1 {
			ratio = 1
		}
		if ratio < -1 {
			ratio = -1
		}
		c.gauges[i].Set(ratio)
	}
}
