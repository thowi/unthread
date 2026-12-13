package main

// Pairing status server. While the bridge is unpaired it runs the QR link flow
// and exposes the live state as JSON at /status on UNTHREAD_BRIDGE_WEB_ADDR (localhost).
// The web app's /pair page polls it (the backend relays it at /api/pair/status)
// and renders the QR, countdown, and paired/failed state, so a device can be
// (re)linked from the browser without SSH. The QR is carried inline as a data:
// URI, so there's no separate image request to break behind a reverse proxy.

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"net/http"
	"sync"
	"time"

	qrcode "github.com/skip2/go-qrcode"
	"go.mau.fi/whatsmeow"
)

type pairingState struct {
	mu      sync.RWMutex
	dataURI string // current QR as a data: URI (embedded in /status, no separate
	// image request, so it can't break behind a reverse proxy path)
	seq      int       // bumped each time the code rotates (drives client refresh)
	expires  time.Time // when the current code lapses
	paired   bool
	pairedAs string
	failed   string // non-empty if pairing errored/timed out
}

func (s *pairingState) setCode(code string, timeout time.Duration) {
	png, err := qrcode.Encode(code, qrcode.Medium, 512)
	s.mu.Lock()
	defer s.mu.Unlock()
	if err == nil {
		s.dataURI = "data:image/png;base64," + base64.StdEncoding.EncodeToString(png)
	}
	s.seq++
	s.expires = time.Now().Add(timeout)
}

func (s *pairingState) setPaired(as string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.paired, s.pairedAs = true, as
}

func (s *pairingState) setFailed(msg string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.failed = msg
}

func (s *pairingState) snapshot() (seq int, expiresIn int, paired bool, as, failed, qr string) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	ei := int(time.Until(s.expires).Seconds())
	if ei < 0 {
		ei = 0
	}
	return s.seq, ei, s.paired, s.pairedAs, s.failed, s.dataURI
}

// serveStatus runs the QR pairing flow while serving its live state as JSON at
// /status on addr. The web app's /pair page polls it and renders the QR (as a
// data: URI), the countdown, and the paired/failed state. Blocks until the phone
// links (session persisted) or the pairing errors/times out.
func serveStatus(ctx context.Context, client *whatsmeow.Client, addr, sessionDB string) error {
	state := &pairingState{}

	mux := http.NewServeMux()
	mux.HandleFunc("/status", func(w http.ResponseWriter, r *http.Request) {
		seq, expiresIn, paired, as, failed, qr := state.snapshot()
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Cache-Control", "no-store")
		json.NewEncoder(w).Encode(map[string]any{
			"seq": seq, "expires_in": expiresIn,
			"paired": paired, "paired_as": as, "failed": failed, "qr": qr,
		})
	})

	srv := &http.Server{Addr: addr, Handler: mux}
	go func() {
		<-ctx.Done()
		shutCtx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		srv.Shutdown(shutCtx)
	}()
	go func() {
		if err := srv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
			logf("pairing status server error: %v", err)
		}
	}()
	logf("pairing status live at http://%s/status (the app's /pair page renders it)", addr)

	qrChan, err := client.GetQRChannel(ctx)
	if err != nil {
		return fmt.Errorf("get QR channel: %w", err)
	}
	if err := client.Connect(); err != nil {
		return fmt.Errorf("connect: %w", err)
	}
	defer client.Disconnect()

	for item := range qrChan {
		switch item.Event {
		case "code":
			state.setCode(item.Code, item.Timeout)
			logf("QR refreshed on the pairing status (valid ~%s)", item.Timeout)
		case "success":
			state.setPaired(safeJID(client))
			logf("PAIRED SUCCESSFULLY as %s. Session saved to %s", safeJID(client), sessionDB)
			// Give the page a moment to poll the success state before we exit.
			select {
			case <-time.After(3 * time.Second):
			case <-ctx.Done():
			}
			return nil
		case "timeout":
			state.setFailed("Pairing timed out. Restart the bridge to try again.")
			return fmt.Errorf("pairing timed out before the code was scanned: Restart the bridge")
		default:
			if item.Error != nil {
				state.setFailed(item.Error.Error())
				return fmt.Errorf("pairing error: %w", item.Error)
			}
		}
	}
	return nil
}
