package main

// The ban tripwire: The whole reason a headless protocol client is safe enough
// to run against a primary account. WhatsApp's enforcement surfaces as typed
// whatsmeow events (verified against this pinned version).
// The moment we see one, we must STOP, not reconnect,
// not retry, because a client that keeps reconnecting into a temporary ban is
// exactly how a temporary ban becomes a permanent one.
//
// Design (deliberately blunt and fail-closed):
//   - Trip on any hostile terminal event (temp ban, logged out, connect failure,
//     client outdated, stream replaced).
//   - Disable auto-reconnect FIRST, then Disconnect, so whatsmeow can't loop.
//   - Persist a marker file. On the next start the daemon refuses to connect
//     until a human removes it: A ban must never be "recovered" automatically.
//   - Exit non-zero with a code systemd is told NOT to auto-restart.
// The fastest human cut is still unlinking the device on the phone (Settings →
// Linked devices); the tripwire is the automated backstop for when nobody's looking.

import (
	"errors"
	"fmt"
	"os"
	"strings"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/store"
	"go.mau.fi/whatsmeow/types/events"
)

// tripExitCode is returned when the tripwire fires. The systemd unit sets
// RestartPreventExitStatus=42 so a ban halts the service instead of relooping.
const tripExitCode = 42

// Tripwire watches events and halts the client on the first hostile one. It is
// created disarmed and armed once we're connected, so a normal startup handshake
// isn't mistaken for trouble.
type Tripwire struct {
	client      *whatsmeow.Client
	trippedFile string
	onTrip      func() // best-effort hook (e.g. final flush) before we exit
}

func NewTripwire(client *whatsmeow.Client, trippedFile string, onTrip func()) *Tripwire {
	return &Tripwire{client: client, trippedFile: trippedFile, onTrip: onTrip}
}

// outdatedPrefix starts the reason of the one trip that is not about the
// account: A 405 rejects the protocol version, and a new build fixes it.
const outdatedPrefix = "CLIENT OUTDATED:"

// tripReason returns a human string if this event is a halt-worthy one, or ""
// to ignore it. Centralized so the exact set is auditable in one place.
func tripReason(evt any) string {
	switch e := evt.(type) {
	case *events.TemporaryBan:
		return fmt.Sprintf("TEMPORARY BAN: %s (expires in %s)", e.Code.String(), banExpiry(e.Expire))
	case *events.LoggedOut:
		return fmt.Sprintf("LOGGED OUT: Reason %s (onConnect=%v). The linked device was removed or the account was actioned.", e.Reason.String(), e.OnConnect)
	case *events.ConnectFailure:
		return fmt.Sprintf("CONNECT FAILURE: %s. Treating as hostile and halting.", e.Reason.String())
	case *events.ClientOutdated:
		return outdatedPrefix + " WhatsApp rejected this protocol version. Halting until the whatsmeow dependency is updated (do NOT keep reconnecting)."
	case *events.StreamReplaced:
		return "STREAM REPLACED: Another client connected with these exact session keys. Halting to avoid a reconnect fight."
	}
	return ""
}

func banExpiry(d time.Duration) string {
	if d <= 0 {
		return "unknown"
	}
	return d.String()
}

// Handle is registered as a whatsmeow event handler. It returns quickly for
// benign events and never blocks the client's dispatch loop for long.
func (t *Tripwire) Handle(evt any) {
	reason := tripReason(evt)
	if reason == "" {
		return
	}
	t.fire(reason)
}

// fire executes the halt sequence. It is safe to call once. The process exits at
// the end, so re-entrancy isn't a concern.
func (t *Tripwire) fire(reason string) {
	banner := "\n" +
		"################################################################\n" +
		"#  unthread bridge: BAN TRIPWIRE FIRED, HALTING             #\n" +
		"################################################################\n" +
		"  " + reason + "\n" +
		"  Action taken: auto-reconnect disabled, disconnected, marker\n" +
		"  written. This service will NOT restart until you remove:\n" +
		"    " + t.trippedFile + "\n" +
		"  Before clearing it, unlink the device on your phone\n" +
		"  (Settings -> Linked devices) and understand why it fired.\n" +
		"################################################################"
	logf("%s", banner)

	// 1. Stop whatsmeow from reconnecting BEFORE we disconnect.
	if t.client != nil {
		t.client.EnableAutoReconnect = false
		t.client.Disconnect()
	}
	// 2. Best-effort final flush of anything already buffered.
	if t.onTrip != nil {
		func() {
			defer func() { _ = recover() }()
			t.onTrip()
		}()
	}
	// 3. Persist the marker so a restart is refused (see markerBlocks).
	if err := writeMarker(t.trippedFile, reason); err != nil {
		logf("WARNING: could not write tripped marker %s: %v", t.trippedFile, err)
	}
	// 4. Exit with the no-restart code.
	os.Exit(tripExitCode)
}

func writeMarker(path, reason string) error {
	body := fmt.Sprintf("tripped_at=%s\nreason=%s\nversion=%s\n",
		time.Now().UTC().Format(time.RFC3339), reason, store.GetWAVersion())
	return os.WriteFile(path, []byte(body), 0o600)
}

// markerBlocks reports whether a previous run tripped. Checked at startup so a
// halted bridge stays halted across restarts until a human intervenes. One
// exception: A client-outdated trip clears itself once this build speaks a
// different protocol version, so deploying the fix is enough (2026-11-18: Root
// was needed only to delete the marker).
func markerBlocks(path string) bool {
	raw, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		return false
	}
	if err != nil {
		return true
	}
	body := string(raw)
	if !strings.Contains(body, "reason="+outdatedPrefix) ||
		strings.Contains(body, "version="+store.GetWAVersion().String()+"\n") {
		return true
	}
	if err := os.Remove(path); err != nil {
		logf("client-outdated marker %s: could not remove: %v", path, err)
		return true
	}
	logf("cleared client-outdated marker %s: This build speaks %s", path, store.GetWAVersion())
	return false
}
