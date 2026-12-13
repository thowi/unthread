package main

// Read-state write-back: the third leg of the bridge's job, alongside capture
// (main.go) and outbound send (send.go). The web app records our triage,
// archiving/snoozing a chat marks it READ in WhatsApp, a snooze lapsing by time
// marks it UNREAD, as an on-demand pending set (GET /api/ingest/wa-web/state/
// pending). This polls that set, applies each via whatsmeow app-state
// (BuildMarkChatAsRead), and acks the outcome (POST .../state/ack). The extension
// does the same, but only while a WhatsApp Web tab is open. The always-on bridge
// closes the loop headless. The queue and its fire-once ledger live server-side
// in api/ingest.py (_pending_actions_sql, wa_state_sync).
//
// A pin or unpin made in the app rides the same queue (BuildPin). It is chat
// state in the same collection, so it needs nothing the read-state path lacks.
//
// SAFETY:
//   - Gated behind cfg.AllowRead (default off): Dark until deliberately enabled,
//     exactly like send. When off we never poll and never touch the account.
//   - App-state mark-read sets YOUR OWN unread flag (syncs across your devices).
//     It does not send per-message read receipts (blue ticks). Strictly more
//     conservative than the extension's send-seen path.
//   - A diverged app state self-heals: A patch the server rejects because our
//     copy of the collection no longer matches its own triggers one rate-limited
//     repair (see repairAppState), after which the rest of the batch is left
//     un-acked rather than retried to exhaustion. See appStateDesynced.
//   - So does a rate limit: WhatsApp throttling the account is not this chat's
//     fault either, so it stops the batch un-acked too (without a repair). See
//     accountFault.
//   - Race-safe by construction: The read watermark is event_ts (the archive/
//     snooze marker), so WhatsApp marks read only UP TO that time: A message
//     that arrived after can't be over-marked and stays unread. No live Store
//     guard needed (unlike the extension, whose markSeen ignores the timestamp).

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/appstate"
	"go.mau.fi/whatsmeow/types"
	waLog "go.mau.fi/whatsmeow/util/log"
)

// stateAction mirrors one row of the server's /state/pending payload.
type stateAction struct {
	ChatID  string `json:"chat_id"`
	Action  string `json:"action"` // "read" | "unread" | "pin" | "unpin"
	EventTs int64  `json:"event_ts"`
}

// stateAck echoes the action key plus the outcome. The server treats 'ok' as
// terminal and retries 'error' to a cap; we never emit 'stale' (the event_ts
// watermark makes over-marking impossible, so there's nothing to skip).
type stateAck struct {
	ChatID  string `json:"chat_id"`
	Action  string `json:"action"`
	EventTs int64  `json:"event_ts"`
	Result  string `json:"result"` // "ok" | "error"
	Detail  string `json:"detail,omitempty"`
}

// How long to wait before attempting another app-state repair. Both steps of it
// are real requests against the live account, and the second one wakes your
// phone: if a repair doesn't take, repeating it every poll is exactly the
// traffic pattern the tripwire exists to catch. Also the grace period for a
// recovery reply, which arrives whenever the phone next comes online.
const appStateRepairCooldown = 10 * time.Minute

// Marker polls the read-state queue and applies each action via app-state.
type Marker struct {
	cfg        *Config
	client     *whatsmeow.Client
	desynced   <-chan struct{} // a failed incoming sync, see desyncLogger
	http       *http.Client
	lastRepair time.Time
}

func NewMarker(cfg *Config, client *whatsmeow.Client, desynced <-chan struct{}) *Marker {
	return &Marker{cfg: cfg, client: client, desynced: desynced,
		http: &http.Client{Timeout: cfg.HTTPTimeout}}
}

// desyncLogger is whatsmeow's client logger, plus a signal on desynced whenever
// it logs a failed INCOMING sync of regular_low. whatsmeow reports that failure
// only as a log line, with no event and no retry, so without this hook a pin or
// mute changed on the phone stays stuck until one of our own writes fails and
// starts the repair. (Seen on prod 2026-11-10: Patch v2709 failed three times.)
type desyncLogger struct {
	waLog.Logger
	desynced chan<- struct{}
}

func (l desyncLogger) Errorf(msg string, args ...any) {
	l.Logger.Errorf(msg, args...)
	if incomingDesync(fmt.Sprintf(msg, args...)) {
		select { // buffered 1: A repair already signalled covers this one
		case l.desynced <- struct{}{}:
		default:
		}
	}
}

func (l desyncLogger) Sub(module string) waLog.Logger {
	return desyncLogger{Logger: l.Logger.Sub(module), desynced: l.desynced}
}

// incomingDesync reports whether a whatsmeow log line is a failed incoming sync
// of the chat-settings collection that only a repair can fix. Matches the text
// of notification.go's handleAppStateNotification.
func incomingDesync(line string) bool {
	return strings.HasPrefix(line, "Failed to sync app state") &&
		strings.Contains(line, string(appstate.WAPatchRegularLow)) &&
		appStateDesynced(line)
}

// appStateDesynced reports whether a failure detail is our app-state copy having
// diverged from the server's, rather than anything about the chat we asked for.
//
// whatsmeow self-heals the ordinary conflict: A 409 means the server holds
// patches we haven't applied, so it applies them from the error response and
// retries once. What it can't fix is our stored LTHash no longer matching the
// chain those patches extend: Verification fails, the retry never happens, and
// every subsequent patch fails identically. The state lives in the store, so it
// survives reconnects. The only exit is discarding the local copy and
// re-downloading it. Matched on text because whatsmeow wraps both causes in the
// same ErrAppStateUpdate. (Seen on prod 2026-07-26: 154 marks failed this way
// over four days, and 150 chats exhausted their retries.)
func appStateDesynced(detail string) bool {
	return strings.Contains(detail, "LTHash") ||
		(strings.Contains(detail, "app state") && strings.Contains(detail, `code="409"`))
}

// rateLimited reports whether a failure is WhatsApp throttling the account.
// Account-wide and transient, so it says nothing about the chat we asked for.
// Acking it is actively harmful: We poll every ReadPollSeconds (15s) and a chat
// parks after WA_STATE_MAX_ATTEMPTS (5), so acked 429s spend a chat's entire
// retry budget inside 75 seconds, far quicker than any rate limit lifts. (Seen
// on prod 2026-08-08: Archiving 27 chats in nine seconds parked all 27.)
func rateLimited(detail string) bool {
	return strings.Contains(detail, "rate-overlimit") ||
		strings.Contains(detail, "status 429")
}

// accountFault reports whether a failure is about the ACCOUNT rather than the
// chat: Our app-state copy has diverged, or WhatsApp is rate-limiting us.
// Neither is fixed by retrying this one chat, and only the first has a repair
// worth attempting (a repair under a rate limit adds requests to what is
// already overlimit).
func accountFault(detail string) bool {
	return appStateDesynced(detail) || rateLimited(detail)
}

// repairAppState tries to make the chat-settings collection usable again, in two
// escalating steps. Returns nil only if it is repaired NOW. Otherwise an error
// saying how far it got. Rate-limited as one unit, see the cooldown.
//
//  1. Drop our copy and re-fetch the collection. Fixes the ordinary case, where
//     only our end had drifted.
//  2. If even the freshly-downloaded snapshot fails to verify, the server's own
//     patch history no longer hashes to what it claims and no amount of
//     re-fetching helps. Ask the PRIMARY device (your phone) for a plaintext copy
//     - WhatsApp's designed remedy for a companion whose state is beyond repair.
//     It replies whenever it is next online, and whatsmeow installs the reply on
//     arrival, so the NEXT poll is what shows whether it worked.
func (m *Marker) repairAppState(ctx context.Context) error {
	if since := time.Since(m.lastRepair); since < appStateRepairCooldown {
		return fmt.Errorf("skipped: last repair %s ago, cooldown %s",
			since.Round(time.Second), appStateRepairCooldown)
	}
	m.lastRepair = time.Now()
	logf("read-state: app state diverged, full resync of %s", appstate.WAPatchRegularLow)
	err := m.client.FetchAppState(ctx, appstate.WAPatchRegularLow, true, false)
	if err == nil {
		return nil
	}
	logf("read-state: resync failed (%v), asking the primary device for a clean copy", err)
	if _, err := m.client.SendPeerMessage(
		ctx, whatsmeow.BuildAppStateRecoveryRequest(appstate.WAPatchRegularLow)); err != nil {
		return fmt.Errorf("recovery request failed: %w", err)
	}
	return fmt.Errorf("asked the primary device for a clean copy, waiting for the reply")
}

// loop polls the read-state queue on a ticker until ctx is cancelled. Own
// goroutine (SendAppState does blocking network I/O). A no-op that never touches
// the network when read-state write-back is disabled.
func (m *Marker) loop(ctx context.Context) {
	if !m.cfg.AllowRead {
		logf("read-state: DISABLED (UNTHREAD_BRIDGE_ALLOW_READ=0), not polling /state/pending")
		return
	}
	logf("read-state: ENABLED, polling every %s", m.cfg.ReadPollSeconds)
	t := time.NewTicker(m.cfg.ReadPollSeconds)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			m.pollOnce(ctx)
		case <-m.desynced:
			if err := m.repairAppState(ctx); err != nil {
				logf("read-state: app state repair after a failed incoming sync: %v", err)
			}
		}
	}
}

// applyOne marks one chat read/unread, or pins/unpins it, on the live account
// via an app-state patch. Both live in the same `regular_low` collection, so a
// pin shares the read-state's repair and abandon rules for free.
func (m *Marker) applyOne(ctx context.Context, a stateAction) stateAck {
	ack := stateAck{ChatID: a.ChatID, Action: a.Action, EventTs: a.EventTs}
	switch a.Action {
	case "read", "unread", "pin", "unpin":
	default:
		ack.Result, ack.Detail = "error", "unknown action "+a.Action
		return ack
	}
	chatJID, err := types.ParseJID(a.ChatID)
	if err != nil {
		ack.Result, ack.Detail = "error", "bad chat jid: "+err.Error()
		return ack
	}
	var patch appstate.PatchInfo
	switch a.Action {
	case "pin", "unpin":
		patch = appstate.BuildPin(chatJID, a.Action == "pin")
	default:
		// Timestamp-only range (nil key): Marks the chat read/unread up to event_ts.
		patch = appstate.BuildMarkChatAsRead(
			chatJID, a.Action == "read", time.Unix(a.EventTs, 0), nil)
	}
	if err := m.client.SendAppState(ctx, patch); err != nil {
		ack.Result, ack.Detail = "error", err.Error()
		return ack
	}
	ack.Result = "ok"
	return ack
}

// pollOnce fetches pending read-state actions, applies each, and acks. A no-op
// (no network call) when disabled or the client isn't connected.
func (m *Marker) pollOnce(ctx context.Context) {
	if !m.cfg.AllowRead || m.client == nil || m.client.Store.ID == nil {
		return
	}
	actions, err := m.fetchPending(ctx)
	if err != nil {
		logf("read-state: fetch pending failed: %v", err)
		return
	}
	if len(actions) == 0 {
		return
	}
	acks, _ := applyBatch(actions,
		func(a stateAction) stateAck { return m.applyOne(ctx, a) },
		func() error { return m.repairAppState(ctx) })
	if len(acks) == 0 {
		return
	}
	if err := m.postAcks(ctx, acks); err != nil {
		logf("read-state: post acks failed (will retry next poll): %v", err)
	}
}

// applyBatch walks the pending actions and returns the acks to post, plus how
// many it abandoned unacked.
//
// Split out of pollOnce, and taking its two effects as arguments, so the abandon
// rule can be exercised without a live account: A real 429 from WhatsApp is not
// something a test can arrange, and this is the rule that cost 150 chats their
// mark-read the one time it was missing.
func applyBatch(
	actions []stateAction,
	apply func(stateAction) stateAck,
	repair func() error,
) (acks []stateAck, abandoned int) {
	acks = make([]stateAck, 0, len(actions))
	for i, a := range actions {
		ack := apply(a)
		if ack.Result != "ok" && appStateDesynced(ack.Detail) {
			if err := repair(); err != nil {
				logf("read-state: app state repair: %v", err)
			} else {
				ack = apply(a)
			}
		}
		if ack.Result != "ok" && accountFault(ack.Detail) {
			// The fault is the account's, not this chat's: either the app state
			// is still diverged after the repair above, or we are rate-limited.
			// Abandon the rest of the batch WITHOUT acking: An ack spends a
			// retry, and five spent retries park a chat as 'gave_up' forever,
			// which is how one outage silently cost 150 chats their mark-read
			// and one bulk archive cost 27 more. Unacked actions stay pending
			// and cost nothing.
			logf("read-state: account-wide fault, abandoning %d action(s) this "+
				"poll (no attempts spent): %s", len(actions)-i, ack.Detail)
			return acks, len(actions) - i
		}
		if ack.Result == "ok" {
			logf("read-state: %s %s (event %d) -> ok", a.Action, a.ChatID, a.EventTs)
		} else {
			logf("read-state: %s %s (event %d) FAILED: %s", a.Action, a.ChatID, a.EventTs, ack.Detail)
		}
		acks = append(acks, ack)
	}
	return acks, 0
}

func (m *Marker) fetchPending(ctx context.Context) ([]stateAction, error) {
	url := strings.TrimRight(m.cfg.BaseURL, "/") + "/api/ingest/wa-web/state/pending"
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Authorization", "Bearer "+m.cfg.Token)
	resp, err := m.http.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, fmt.Errorf("pending %s: %s", resp.Status, strings.TrimSpace(string(body)))
	}
	var out struct {
		Actions []stateAction `json:"actions"`
	}
	if err := json.Unmarshal(body, &out); err != nil {
		return nil, err
	}
	return out.Actions, nil
}

func (m *Marker) postAcks(ctx context.Context, acks []stateAck) error {
	body, err := json.Marshal(map[string][]stateAck{"acks": acks})
	if err != nil {
		return err
	}
	url := strings.TrimRight(m.cfg.BaseURL, "/") + "/api/ingest/wa-web/state/ack"
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, url, bytes.NewReader(body))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+m.cfg.Token)
	resp, err := m.http.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	io.Copy(io.Discard, io.LimitReader(resp.Body, 4096))
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return fmt.Errorf("ack %s", resp.Status)
	}
	return nil
}
