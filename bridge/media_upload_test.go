package main

import (
	"context"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"

	"go.mau.fi/whatsmeow"
)

// The upload path waits for the message envelope instead of racing it. See
// mediaWorker.upload: The bytes and the envelope travel separately, and a PUT
// that overtakes the envelope gets a 404 it must sit out, not give up on.

// countingServer answers each PUT with the next status in `plan`, repeating the
// last one forever, and records the bodies it accepted.
type countingServer struct {
	mu     sync.Mutex
	tries  int
	bodies [][]byte
}

func newCountingServer(t *testing.T, plan []int) (*countingServer, *Config) {
	t.Helper()
	cs := &countingServer{}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		cs.mu.Lock()
		defer cs.mu.Unlock()
		status := plan[min(cs.tries, len(plan)-1)]
		cs.tries++
		if status < 300 {
			b, _ := io.ReadAll(r.Body)
			cs.bodies = append(cs.bodies, b)
		}
		w.WriteHeader(status)
	}))
	t.Cleanup(srv.Close)
	// Milliseconds, so a test that must exhaust the window finishes in one.
	return cs, &Config{
		BaseURL:          srv.URL,
		Token:            "t",
		FlushInterval:    time.Millisecond,
		HTTPTimeout:      5 * time.Second,
		MediaRetryWindow: 200 * time.Millisecond,
	}
}

func (cs *countingServer) count() int {
	cs.mu.Lock()
	defer cs.mu.Unlock()
	return cs.tries
}

func upload(t *testing.T, cfg *Config, data []byte) {
	t.Helper()
	w := &mediaWorker{cfg: cfg, http: &http.Client{Timeout: cfg.HTTPTimeout}}
	w.upload(context.Background(), mediaJob{chatID: "c@g.us", keyID: "K1", mime: "image/jpeg"}, data)
}

// The bug this fixes: A pipeline run holds the DB lock for minutes, so the
// envelope is far more than 3 flushes late. The old loop dropped the bytes after
// ~15 seconds and the image was lost for good.
func TestUploadWaitsOutALateEnvelope(t *testing.T) {
	cs, cfg := newCountingServer(t, []int{404, 404, 404, 404, 404, 404, 201})
	upload(t, cfg, []byte("jpegbytes"))

	if cs.count() != 7 {
		t.Errorf("tries = %d, want 7 (six 404s then the envelope lands)", cs.count())
	}
	if len(cs.bodies) != 1 || string(cs.bodies[0]) != "jpegbytes" {
		t.Errorf("accepted bodies = %q, want one %q", cs.bodies, "jpegbytes")
	}
}

// A restarting backend answers nothing at all, and 502/503 is the same seen
// through the reverse proxy. Those cost six attachments in 18 days of logs,
// because anything that was not a 404 used to be terminal on the first try.
func TestUploadRetriesAnUnavailableServer(t *testing.T) {
	cs, cfg := newCountingServer(t, []int{503, 502, 201})
	upload(t, cfg, []byte("x"))

	if cs.count() != 3 {
		t.Errorf("tries = %d, want 3 (503, 502, then ok)", cs.count())
	}
	if len(cs.bodies) != 1 {
		t.Errorf("accepted %d bodies, want 1", len(cs.bodies))
	}
}

// Terminal errors must not be retried: The bytes will never be accepted, and the
// phone backfill covers the message.
func TestUploadDoesNotRetryATerminalError(t *testing.T) {
	cs, cfg := newCountingServer(t, []int{http.StatusRequestEntityTooLarge})
	upload(t, cfg, []byte("toobig"))

	if cs.count() != 1 {
		t.Errorf("tries = %d, want 1 (413 is terminal)", cs.count())
	}
}

// Patience is bounded, and the backoff grows, so an envelope that truly never
// arrives costs a handful of requests rather than one per flush interval.
func TestUploadGivesUpAtTheWindowWithBackoff(t *testing.T) {
	cs, cfg := newCountingServer(t, []int{404})
	started := time.Now()
	upload(t, cfg, []byte("x"))
	elapsed := time.Since(started)

	if elapsed < cfg.MediaRetryWindow {
		t.Errorf("gave up after %s, want at least the %s window", elapsed, cfg.MediaRetryWindow)
	}
	if elapsed > 10*cfg.MediaRetryWindow {
		t.Errorf("took %s, want the window to bound it", elapsed)
	}
	// Doubling from 1ms over a 200ms window: ~8 tries. A flat retry would be ~200.
	if n := cs.count(); n < 4 || n > 20 {
		t.Errorf("tries = %d, want a backed-off handful (4..20)", n)
	}
}

// fakeDownload fails with each error in `plan` in turn, then returns the bytes.
func fakeDownload(plan ...error) (*int, func(context.Context, whatsmeow.DownloadableMessage) ([]byte, error)) {
	tries := 0
	return &tries, func(context.Context, whatsmeow.DownloadableMessage) ([]byte, error) {
		tries++
		if tries <= len(plan) {
			return nil, plan[tries-1]
		}
		return []byte("jpegbytes"), nil
	}
}

func fetch(cfg *Config, dl func(context.Context, whatsmeow.DownloadableMessage) ([]byte, error)) bool {
	w := &mediaWorker{cfg: cfg, download: dl}
	_, ok := w.fetch(context.Background(), mediaJob{keyID: "K1"})
	return ok
}

// The 2026-11-01 loss: A DNS outage outlasted one download attempt, which used
// to be the only one.
func TestDownloadWaitsOutANetworkOutage(t *testing.T) {
	_, cfg := newCountingServer(t, []int{201})
	dns := &net.DNSError{Err: "server misbehaving", Name: "media-fra3-1.cdn.whatsapp.net"}
	timeout := fmt.Errorf("failed to download media from last host: %w", context.DeadlineExceeded)
	tries, dl := fakeDownload(dns, timeout, whatsmeow.DownloadHTTPError{Response: &http.Response{StatusCode: 503}})
	if !fetch(cfg, dl) || *tries != 4 {
		t.Errorf("ok after %d tries, want success on the 4th", *tries)
	}
}

// Expired or corrupt media never heals, so it must not hold up the queue.
func TestDownloadDoesNotRetryATerminalError(t *testing.T) {
	_, cfg := newCountingServer(t, []int{201})
	for _, err := range []error{whatsmeow.ErrMediaDownloadFailedWith410, whatsmeow.ErrInvalidMediaHMAC} {
		tries, dl := fakeDownload(err)
		if fetch(cfg, dl) || *tries != 1 {
			t.Errorf("%v: tries = %d, want 1 and no success", err, *tries)
		}
	}
}
