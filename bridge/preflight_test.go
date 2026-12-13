package main

import (
	"context"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"
)

// HTTPTimeout is load-bearing: pingServer derives its request context from it,
// so a zero one expires before the call leaves and every ping reads as
// unreachable.
func ingestorFor(url string) *Ingestor {
	return NewIngestor(&Config{BaseURL: url, Token: "t", HTTPTimeout: 2 * time.Second})
}

// A backend that is still starting is waited out. This is the deploy race: Both
// units restart together and the bridge used to lose it by milliseconds.
func TestWaitForServerRetriesUntilItAnswers(t *testing.T) {
	var hits int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		if atomic.AddInt32(&hits, 1) < 3 {
			// Not listening yet, as far as the client can tell.
			hj, _ := w.(http.Hijacker)
			c, _, _ := hj.Hijack()
			c.Close()
			return
		}
		w.WriteHeader(http.StatusOK)
	}))
	defer srv.Close()

	if err := ingestorFor(srv.URL).WaitForServer(context.Background()); err != nil {
		t.Fatalf("WaitForServer = %v, want nil once the server answers", err)
	}
	if got := atomic.LoadInt32(&hits); got < 3 {
		t.Errorf("gave up after %d attempts", got)
	}
}

// A server that ANSWERS with a no is a misconfiguration. Failing fast on it is
// the reason the preflight exists, so it must not be retried away.
func TestWaitForServerFailsFastOnARejection(t *testing.T) {
	var hits int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		atomic.AddInt32(&hits, 1)
		w.WriteHeader(http.StatusUnauthorized)
	}))
	defer srv.Close()

	start := time.Now()
	err := ingestorFor(srv.URL).WaitForServer(context.Background())
	if err == nil {
		t.Fatal("a 401 must not be retried away")
	}
	if hits != 1 {
		t.Errorf("asked %d times, want 1", hits)
	}
	if time.Since(start) > preflightRetry {
		t.Errorf("took %s: It waited instead of failing fast", time.Since(start))
	}
}

// Shutdown during the wait returns rather than holding the process open.
func TestWaitForServerStopsOnShutdown(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	// Nothing listens here, so the first ping is unreachable and it would wait.
	if err := ingestorFor("http://127.0.0.1:1").WaitForServer(ctx); err == nil {
		t.Fatal("want an error on a cancelled context")
	}
}
