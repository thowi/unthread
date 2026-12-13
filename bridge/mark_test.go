package main

import (
	"encoding/json"
	"testing"

	waLog "go.mau.fi/whatsmeow/util/log"
)

// applyOne's validation paths return before any client use, so a nil-client
// Marker is safe to exercise them (a valid action would reach SendAppState).
func TestApplyOneRejectsBadInput(t *testing.T) {
	m := &Marker{}

	ack := m.applyOne(nil, stateAction{ChatID: "49them@s.whatsapp.net", Action: "bogus"})
	if ack.Result != "error" {
		t.Fatalf("unknown action should error, got %q", ack.Result)
	}

	ack = m.applyOne(nil, stateAction{ChatID: "not a jid", Action: "read"})
	if ack.Result != "error" {
		t.Fatalf("bad chat jid should error, got %q", ack.Result)
	}

	// the ack must echo the action key so the server's fire-once ledger matches
	if ack.ChatID != "not a jid" || ack.Action != "read" {
		t.Fatalf("ack key not echoed: %+v", ack)
	}

	// pin is a known action: It gets past the action check and fails later.
	ack = m.applyOne(nil, stateAction{ChatID: "not a jid", Action: "pin"})
	if ack.Result != "error" || ack.Detail == "unknown action pin" {
		t.Fatalf("pin should pass the action check, got %+v", ack)
	}
}

// A diverged app state must be told apart from a per-chat failure: The first
// stops the batch un-acked, the second spends a retry. Both strings below are
// verbatim from prod's wa_state_sync.detail.
func TestAppStateDesynced(t *testing.T) {
	desync := []string{
		`server returned error updating app state (regular_low): <error code="409" ` +
			`text="conflict"/> (also, applying patches in the response failed: failed ` +
			`to decode app state regular_low patches: failed to verify patch v210: ` +
			`mismatching LTHash)`,
		`server returned error updating app state (regular_low): <error code="409" text="conflict"/>`,
	}
	for _, d := range desync {
		if !appStateDesynced(d) {
			t.Errorf("want desync for %.60s...", d)
		}
	}
	fine := []string{
		"bad chat jid: invalid jid",
		"unknown action bogus",
		"websocket disconnected",
		`server returned error updating app state (regular_low): <error code="500" text="internal"/>`,
	}
	for _, d := range fine {
		if appStateDesynced(d) {
			t.Errorf("want NOT desync for %q", d)
		}
	}
}

// A rate limit must be told apart from a per-chat failure for the same reason a
// desync is: It stops the batch un-acked instead of spending a retry. The first
// string is verbatim from prod's wa_state_sync.detail (all 27 rows parked on
// 2026-08-08 carried it).
func TestRateLimited(t *testing.T) {
	limited := []string{
		"info query returned status 429: rate-overlimit",
		"server returned status 429",
	}
	for _, d := range limited {
		if !rateLimited(d) {
			t.Errorf("want rate-limited for %q", d)
		}
		if !accountFault(d) {
			t.Errorf("want account fault for %q", d)
		}
	}
	fine := []string{
		"bad chat jid: invalid jid",
		"unknown action bogus",
		"websocket disconnected",
		`server returned error updating app state (regular_low): <error code="500" text="internal"/>`,
	}
	for _, d := range fine {
		if rateLimited(d) {
			t.Errorf("want NOT rate-limited for %q", d)
		}
		if accountFault(d) {
			t.Errorf("want NOT account fault for %q", d)
		}
	}
	// A desync is an account fault too, but not a rate limit: Only the desync
	// branch attempts a repair, and repairing under a 429 is the wrong move.
	desync := "failed to verify patch v210: mismatching LTHash"
	if rateLimited(desync) {
		t.Errorf("desync must not read as a rate limit")
	}
	if !accountFault(desync) {
		t.Errorf("desync must still be an account fault")
	}
}

// The /state/pending payload the server sends must parse into stateAction.
func TestStateActionUnmarshal(t *testing.T) {
	var out struct {
		Actions []stateAction `json:"actions"`
	}
	body := `{"actions":[{"chat_id":"49them@s.whatsapp.net","action":"read","event_ts":1700000000}],"cap":25}`
	if err := json.Unmarshal([]byte(body), &out); err != nil {
		t.Fatal(err)
	}
	if len(out.Actions) != 1 {
		t.Fatalf("want 1 action, got %d", len(out.Actions))
	}
	a := out.Actions[0]
	if a.ChatID != "49them@s.whatsapp.net" || a.Action != "read" || a.EventTs != 1700000000 {
		t.Fatalf("parsed wrong: %+v", a)
	}
}

// The ack body must match what /state/ack expects: {"acks":[{chat_id,action,
// event_ts,result,detail?}]}, and omit detail when empty.
func TestStateAckMarshal(t *testing.T) {
	body, err := json.Marshal(map[string][]stateAck{"acks": {
		{ChatID: "c@s.whatsapp.net", Action: "read", EventTs: 42, Result: "ok"},
	}})
	if err != nil {
		t.Fatal(err)
	}
	got := string(body)
	want := `{"acks":[{"chat_id":"c@s.whatsapp.net","action":"read","event_ts":42,"result":"ok"}]}`
	if got != want {
		t.Fatalf("ack json mismatch:\n got %s\nwant %s", got, want)
	}
}

// What the rate-limit guard is FOR, as opposed to what it recognises. A 429 must
// abandon the rest of the poll unacked: An ack spends one of five attempts, and
// a spent-out chat parks as 'gave_up' forever. Archiving 27 chats in nine
// seconds parked all 27 the one time this was missing (prod, 2026-08-08).
func TestApplyBatchAbandonsTheRestOnARateLimit(t *testing.T) {
	actions := []stateAction{
		{Action: "read", ChatID: "a@g.us", EventTs: 1},
		{Action: "read", ChatID: "b@g.us", EventTs: 2},
		{Action: "read", ChatID: "c@g.us", EventTs: 3},
		{Action: "read", ChatID: "d@g.us", EventTs: 4},
	}
	var tried []string
	apply := func(a stateAction) stateAck {
		tried = append(tried, a.ChatID)
		if a.ChatID == "b@g.us" {
			return stateAck{Result: "error", Detail: "info query returned status 429: rate-overlimit"}
		}
		return stateAck{Result: "ok"}
	}
	repaired := 0
	acks, abandoned := applyBatch(actions, apply, func() error { repaired++; return nil })

	if len(acks) != 1 {
		t.Fatalf("acked %d, want only the one that succeeded before the 429", len(acks))
	}
	if abandoned != 3 {
		t.Errorf("abandoned %d, want 3 (the 429'd one and the two behind it)", abandoned)
	}
	if len(tried) != 2 {
		t.Errorf("asked WhatsApp %d times (%v), want 2: C and d must not be attempted", len(tried), tried)
	}
	if repaired != 0 {
		t.Errorf("repaired %d times; a repair under a 429 adds requests to what is already overlimit", repaired)
	}
}

// A desync gets ONE repair and a second attempt. Only if it still fails is the
// batch abandoned: The repair is the whole reason that branch exists.
func TestApplyBatchRepairsADesyncOnce(t *testing.T) {
	desync := "failed to verify patch v210: mismatching LTHash"
	actions := []stateAction{{Action: "read", ChatID: "a@g.us", EventTs: 1}}

	attempts, repaired := 0, 0
	acks, abandoned := applyBatch(actions, func(stateAction) stateAck {
		attempts++
		if attempts == 1 {
			return stateAck{Result: "error", Detail: desync}
		}
		return stateAck{Result: "ok"}
	}, func() error { repaired++; return nil })

	if repaired != 1 || attempts != 2 {
		t.Fatalf("repaired %d / attempted %d, want 1 / 2", repaired, attempts)
	}
	if abandoned != 0 || len(acks) != 1 || acks[0].Result != "ok" {
		t.Errorf("acks=%+v abandoned=%d, want the retry's ok acked", acks, abandoned)
	}
}

// A failure that is about the CHAT, not the account, is acked and the batch
// carries on: That ack is what eventually parks a genuinely broken chat.
func TestApplyBatchAcksAnOrdinaryFailureAndContinues(t *testing.T) {
	actions := []stateAction{
		{Action: "read", ChatID: "a@g.us", EventTs: 1},
		{Action: "read", ChatID: "b@g.us", EventTs: 2},
	}
	acks, abandoned := applyBatch(actions, func(a stateAction) stateAck {
		if a.ChatID == "a@g.us" {
			return stateAck{Result: "error", Detail: "bad chat jid: invalid jid"}
		}
		return stateAck{Result: "ok"}
	}, func() error { t.Fatal("must not repair for a chat-level fault"); return nil })

	if abandoned != 0 || len(acks) != 2 {
		t.Fatalf("acks=%d abandoned=%d, want both acked and nothing abandoned", len(acks), abandoned)
	}
	if acks[0].Result != "error" || acks[1].Result != "ok" {
		t.Errorf("acks=%+v, want the failure acked as an error and the next one ok", acks)
	}
}

// A failed INCOMING sync must start the repair: whatsmeow only logs it. The
// regular_low lines are verbatim from prod's bridge log (2026-11-10).
func TestIncomingDesync(t *testing.T) {
	repair := []string{
		"Failed to sync app state after notification: failed to decode app state " +
			"regular_low patches: failed to verify patch v2709: mismatching LTHash",
	}
	ignore := []string{
		// another collection: Its pins and mutes are not ours to repair
		"Failed to sync app state after notification: failed to decode app state " +
			"regular_high patches: failed to verify patch v12: mismatching LTHash",
		// a disconnect is not a divergence
		"Failed to sync app state after notification: websocket not connected",
		"Failed to get current app state regular_low version for 1.2: sql error",
	}
	for _, s := range repair {
		if !incomingDesync(s) {
			t.Errorf("should start a repair: %q", s)
		}
	}
	for _, s := range ignore {
		if incomingDesync(s) {
			t.Errorf("should not start a repair: %q", s)
		}
	}
}

// The hook must pass every line through and signal at most once while a
// signal is still unread, so a burst of failures queues a single repair.
func TestDesyncLoggerSignalsOnce(t *testing.T) {
	ch := make(chan struct{}, 1)
	l := desyncLogger{Logger: waLog.Noop, desynced: ch}
	line := "Failed to sync app state after notification: %v"
	err := "failed to decode app state regular_low patches: failed to verify patch v2709: mismatching LTHash"
	l.Errorf(line, err)
	l.Sub("Socket").Errorf(line, err) // must not block on the full channel
	if len(ch) != 1 {
		t.Fatalf("want 1 queued signal, got %d", len(ch))
	}
	l.Errorf("Failed to sync app state after notification: %v", "websocket not connected")
	<-ch
	if len(ch) != 0 {
		t.Fatalf("an unrelated error must not signal")
	}
}
