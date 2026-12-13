package main

// WhatsApp's own per-chat MUTE, captured so the app can stop inventing its own
// answer to "is this worth interrupting me for". Muting a chat on the phone is an
// explicit instruction. Every heuristic we had was a guess at the same thing.
// And its PIN, which tops the app's chat list the way it tops WhatsApp's.
//
// Nothing here talks to WhatsApp. whatsmeow already syncs the `regular_low`
// app-state collection and writes every mute and pin mutation into its own store
// (appstate.go: IndexMute -> PutMutedUntil, IndexPin -> PutPinned), with no
// handler of ours involved. So this is pure local plumbing: Read what is already
// there, forward it, keep it current from events.Mute and events.Pin.
//
// Two sources, same shape, mirroring group.go:
//   - syncSettings at connect: The whole table, so an unmute made while we were
//     down still lands.
//   - events.Mute / events.Pin: Live deltas, so the snapshot doesn't go stale
//     between connects.
//   - syncSettings again after a full sync of regular_low (handleAppStateSync),
//     which updates the store without firing the live deltas.

import (
	"context"
	"database/sql"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/appstate"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

// bufSettings is one chat's settings on its way to the ingest buffer.
type bufSettings struct {
	chatID string
	s      SettingsOut
}

// mutedUntilOf maps a MuteAction to the wire value. Same encoding whatsmeow uses
// in its store, so the snapshot and the live path can't disagree: 0 = not muted,
// -1 = muted forever, otherwise the unix second the mute expires.
//
// The action's own timestamp is MILLIseconds, and forever arrives as a negative
// end-timestamp rather than a flag. Both conversions are easy to get backwards,
// which is why they live in one tested function instead of at each call site.
func mutedUntilOf(muted bool, endTimestampMS int64) int64 {
	switch {
	case !muted:
		return 0
	// Forever arrives two ways: a negative end-timestamp, and WhatsApp's
	// "Always", which carries no end timestamp at all.
	case endTimestampMS <= 0:
		return -1
	default:
		return endTimestampMS / 1000
	}
}

// syncSettings snapshots every chat setting whatsmeow holds.
//
// It reads whatsmeow's table directly, which is a deliberate reach into another
// package's schema. The alternative is worse: the store interface exposes only
// GetChatSettings(oneJID), so a snapshot would mean guessing the chat list, and
// the 1:1 chats (which have no roster to enumerate) would be the ones we
// missed. The table is two columns we already depend on the meaning of, and a
// schema change surfaces as an error here rather than as silently absent mutes.
//
// EVERY row is forwarded, not just the muted ones: An unmute leaves a row with
// muted_until = 0, and that zero is exactly what clears our side. Sending only
// the muted rows would make unmuting invisible.
//
// Best-effort, like syncGroups: A failure leaves the previous state in place and
// the next connect retries.
func syncSettings(ctx context.Context, client *whatsmeow.Client, dbPath string,
	settingsCh chan<- bufSettings) {
	if client == nil || client.Store == nil || client.Store.ID == nil {
		return
	}
	db, err := sql.Open("sqlite", "file:"+dbPath+"?mode=ro")
	if err != nil {
		logf("settings sync: open %s: %v", dbPath, err)
		return
	}
	defer db.Close()

	rows, err := db.QueryContext(ctx,
		"SELECT chat_jid, muted_until, pinned FROM whatsmeow_chat_settings WHERE our_jid = ?",
		client.Store.ID.String())
	if err != nil {
		logf("settings sync: %v", err)
		return
	}
	defer rows.Close()

	n, muted, pinnedN := 0, 0, 0
	for rows.Next() {
		var jid string
		var mutedUntil int64
		var pinned bool
		if err := rows.Scan(&jid, &mutedUntil, &pinned); err != nil {
			logf("settings sync: scan: %v", err)
			return
		}
		parsed, err := types.ParseJID(jid)
		if err != nil {
			continue
		}
		chatID := normalizeChatID(resolvePNForChat(ctx, client, parsed).String())
		if skipChat(chatID) {
			continue
		}
		if mutedUntil != 0 {
			muted++
		}
		if pinned {
			pinnedN++
		}
		send(ctx, settingsCh, bufSettings{chatID: chatID,
			s: SettingsOut{MutedUntil: &mutedUntil, Pinned: &pinned}})
		n++
	}
	if err := rows.Err(); err != nil {
		logf("settings sync: %v", err)
		return
	}
	logf("settings sync: forwarded %d chats (%d muted, %d pinned)", n, muted, pinnedN)
}

// handleMute forwards a live mute/unmute made on another device. LID chats
// resolve to their PN like messages do, so the setting lands on the same chat row
// the messages did.
func handleMute(ctx context.Context, client *whatsmeow.Client,
	settingsCh chan<- bufSettings, e *events.Mute) {
	if e.Action == nil {
		return
	}
	chatID := normalizeChatID(resolvePNForChat(ctx, client, e.JID).String())
	if skipChat(chatID) {
		return
	}
	until := mutedUntilOf(e.Action.GetMuted(), e.Action.GetMuteEndTimestamp())
	send(ctx, settingsCh, bufSettings{chatID: chatID, s: SettingsOut{MutedUntil: &until}})
}

// handleAppStateSync re-forwards the whole settings table once regular_low has
// been fully synced. whatsmeow fires no events.Mute or events.Pin on a full sync
// or on the phone's recovery copy (EmitAppStateEventsOnFullSync is off), and the
// mark.go repair ladder leaves the collection at version 0, so after a desync
// EVERY later sync is a full one. Without this, an unpin made on the phone
// during the outage reached whatsmeow's store but never the app.
func handleAppStateSync(ctx context.Context, client *whatsmeow.Client, dbPath string,
	settingsCh chan<- bufSettings, e *events.AppStateSyncComplete) {
	if e.Name != appstate.WAPatchRegularLow {
		return
	}
	logf("settings sync: regular_low fully synced to v%d (recovery %v)", e.Version, e.Recovery)
	go syncSettings(ctx, client, dbPath, settingsCh)
}

// handlePin forwards a live pin/unpin made on another device, or the echo of
// one this bridge made for the app (mark.go). Same LID resolution as handleMute.
func handlePin(ctx context.Context, client *whatsmeow.Client,
	settingsCh chan<- bufSettings, e *events.Pin) {
	if e.Action == nil {
		return
	}
	chatID := normalizeChatID(resolvePNForChat(ctx, client, e.JID).String())
	if skipChat(chatID) {
		return
	}
	pinned := e.Action.GetPinned()
	send(ctx, settingsCh, bufSettings{chatID: chatID, s: SettingsOut{Pinned: &pinned}})
}
