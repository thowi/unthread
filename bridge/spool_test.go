package main

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
)

// A deploy stops the server, then the bridge: The buffer must survive.
func TestSpoolCarriesTheBufferOverARestart(t *testing.T) {
	spool := filepath.Join(t.TempDir(), "unthread-bridge.spool.json")
	down := NewIngestor(&Config{BaseURL: "http://127.0.0.1:1"})
	down.AddMessage("a@s.whatsapp.net", false, "Ann", OutMsg{KeyID: "K1", Timestamp: 1})
	down.AddReceipt(ReceiptOut{ChatID: "a@s.whatsapp.net", TargetStanzaID: "K0", Actor: "a@s.whatsapp.net", Kind: "read"})
	down.finalFlush(context.Background(), spool)
	if _, err := os.Stat(spool); err != nil {
		t.Fatalf("no spool after a failed final flush: %v", err)
	}

	var got Envelope
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == waWebPath {
			_ = json.NewDecoder(r.Body).Decode(&got)
		}
	}))
	defer srv.Close()
	up := NewIngestor(&Config{BaseURL: srv.URL})
	if err := up.LoadSpool(spool); err != nil {
		t.Fatal(err)
	}
	if up.nMsgs != 1 || len(up.receipts) != 1 {
		t.Fatalf("loaded %d messages, %d receipts, want 1 and 1", up.nMsgs, len(up.receipts))
	}
	if _, err := os.Stat(spool); err != nil {
		t.Fatal("spool deleted before anything was sent")
	}
	if err := up.Flush(context.Background()); err != nil {
		t.Fatal(err)
	}
	if _, ok := got.Chats["a@s.whatsapp.net"].Messages[msgMapKey(OutMsg{KeyID: "K1"})]; !ok {
		t.Fatalf("spooled message not sent: %+v", got.Chats)
	}
	if _, err := os.Stat(spool); !os.IsNotExist(err) {
		t.Fatal("spool kept after a full flush")
	}
}

func TestNoSpoolWhenNothingIsBuffered(t *testing.T) {
	spool := filepath.Join(t.TempDir(), "s.json")
	NewIngestor(&Config{BaseURL: "http://127.0.0.1:1"}).finalFlush(context.Background(), spool)
	if _, err := os.Stat(spool); !os.IsNotExist(err) {
		t.Fatal("empty buffer wrote a spool")
	}
}
