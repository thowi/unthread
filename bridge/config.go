package main

import (
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"time"
)

// Config is the daemon's whole runtime surface, all from the environment so the
// systemd EnvironmentFile (the same .env pattern the Python service uses) is the
// single source of truth: A base URL + the wa-web ingest token, plus
// daemon-local paths and pacing.
type Config struct {
	BaseURL string // VPS base, e.g. https://app.example.com (no trailing /api)
	Token   string // UNTHREAD_INGEST_TOKEN: Bearer auth for the ingest endpoint

	SessionDB   string // whatsmeow device-session SQLite file (the linked-device keys)
	TrippedFile string // marker written when the ban tripwire fires. Blocks restart
	SpoolFile   string // the buffer a failed final flush leaves behind (spool.go)

	FlushInterval time.Duration // how often a non-empty buffer is POSTed
	FlushMaxMsgs  int           // force a flush once this many messages are buffered
	HTTPTimeout   time.Duration // per-request timeout for ingest POSTs

	// HistorySync forwards the on-link history blob WhatsApp sends after pairing.
	// On by default: it's the bridge's one-time backfill of recent history.
	HistorySync bool

	// AllowSend gates the OUTBOUND path: When off (the default), the bridge never
	// polls the send queue and never sends anything: The whole feature is dark.
	// Flip to 1 only after a supervised live-fire test. See docs/wa-send.md.
	AllowSend       bool
	SendPollSeconds time.Duration // how often to poll for queued outbound actions

	// AllowRead gates the READ-STATE write-back path: When off (the default), the
	// bridge never polls /state/pending and never marks anything read/unread on
	// WhatsApp: Dark like AllowSend. When on, it applies our archive/snooze
	// triage to the live account via app-state (BuildMarkChatAsRead). Flip
	// to 1 only after a supervised check. See docs/wa-readstate-writeback.md.
	AllowRead       bool
	ReadPollSeconds time.Duration // how often to poll for pending read-state actions

	// AllowMedia gates the MEDIA download path. Unlike AllowSend/AllowRead it is ON
	// by default: Downloading decrypted media is a READ (capture), the same class as
	// messages/contacts/reactions which also run unconditionally, not a write-back
	// to the account. When on, the bridge downloads image/voice bytes for the LIVE
	// media it forwards and PUTs them to /api/ingest/wa-web/media, so recent media
	// appears without waiting for the next phone backup. Set 0 as a kill-switch if
	// the extra WhatsApp media-server traffic ever needs to stop.
	AllowMedia    bool
	MediaMaxBytes int // skip media larger than this (the server caps at 10 MiB too)

	// MediaRetryWindow is how long a downloaded attachment keeps trying to reach
	// the server before its bytes are dropped. It has to outlast a pipeline run:
	// That run holds the DB lock and rejects every envelope flush with 409, so the
	// message the bytes attach to can be minutes late, and a PUT before it lands
	// gets a 404. Observed lock windows reach ~8 minutes.
	MediaRetryWindow time.Duration
}

func env(key, def string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return def
}

func envInt(key string, def int) int {
	if v := os.Getenv(key); v != "" {
		if n, err := strconv.Atoi(v); err == nil {
			return n
		}
	}
	return def
}

func envBool(key string, def bool) bool {
	if v := os.Getenv(key); v != "" {
		if b, err := strconv.ParseBool(v); err == nil {
			return b
		}
	}
	return def
}

// LoadConfig reads the environment and applies defaults. It fails fast if a
// required secret is missing, so a misconfigured unit never silently connects
// to WhatsApp and buffers into the void.
func LoadConfig() (*Config, error) {
	dataDir := env("UNTHREAD_BRIDGE_DATA_DIR", ".")
	c := &Config{
		BaseURL:       env("UNTHREAD_BRIDGE_BASE_URL", os.Getenv("UNTHREAD_BASE_URL")),
		Token:         env("UNTHREAD_BRIDGE_TOKEN", os.Getenv("UNTHREAD_INGEST_TOKEN")),
		SessionDB:     env("UNTHREAD_BRIDGE_SESSION_DB", filepath.Join(dataDir, "unthread-bridge-session.db")),
		TrippedFile:   env("UNTHREAD_BRIDGE_TRIPPED_FILE", filepath.Join(dataDir, "unthread-bridge.tripped")),
		SpoolFile:     filepath.Join(dataDir, "unthread-bridge.spool.json"),
		FlushInterval: time.Duration(envInt("UNTHREAD_BRIDGE_FLUSH_SECONDS", 5)) * time.Second,
		FlushMaxMsgs:  envInt("UNTHREAD_BRIDGE_FLUSH_MAX_MSGS", 200),
		HTTPTimeout:   time.Duration(envInt("UNTHREAD_BRIDGE_HTTP_TIMEOUT_SECONDS", 30)) * time.Second,
		HistorySync:   envBool("UNTHREAD_BRIDGE_HISTORY_SYNC", true),
		AllowSend:     envBool("UNTHREAD_BRIDGE_ALLOW_SEND", false),
		SendPollSeconds: time.Duration(
			envInt("UNTHREAD_BRIDGE_SEND_POLL_SECONDS", 2)) * time.Second,
		AllowRead: envBool("UNTHREAD_BRIDGE_ALLOW_READ", false),
		ReadPollSeconds: time.Duration(
			envInt("UNTHREAD_BRIDGE_READ_POLL_SECONDS", 15)) * time.Second,
		AllowMedia:    envBool("UNTHREAD_BRIDGE_ALLOW_MEDIA", true),
		MediaMaxBytes: envInt("UNTHREAD_BRIDGE_MEDIA_MAX_BYTES", 10*1024*1024),
		MediaRetryWindow: time.Duration(
			envInt("UNTHREAD_BRIDGE_MEDIA_RETRY_SECONDS", 900)) * time.Second,
	}
	if c.SendPollSeconds <= 0 {
		c.SendPollSeconds = 2 * time.Second
	}
	if c.ReadPollSeconds <= 0 {
		c.ReadPollSeconds = 15 * time.Second
	}
	if c.BaseURL == "" {
		return nil, fmt.Errorf("UNTHREAD_BRIDGE_BASE_URL (or UNTHREAD_BASE_URL) is required")
	}
	if c.Token == "" {
		return nil, fmt.Errorf("UNTHREAD_BRIDGE_TOKEN (or UNTHREAD_INGEST_TOKEN) is required")
	}
	if c.FlushInterval <= 0 {
		c.FlushInterval = 5 * time.Second
	}
	if c.FlushMaxMsgs <= 0 {
		c.FlushMaxMsgs = 200
	}
	if c.MediaRetryWindow <= 0 {
		c.MediaRetryWindow = 15 * time.Minute
	}
	return c, nil
}
