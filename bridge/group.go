package main

// Group metadata: The one thing the bridge did NOT capture that the phone backup
// did. Before this, `chats.n_members` came only from contacts.py reading the
// phone's roster, so it was as stale as the last backup, and WhatsApp's
// "only admins can send" (announce) setting wasn't available at all.
//
// Two sources, same shape:
//   - GetJoinedGroups at connect: a full snapshot of every group we're in.
//   - events.GroupInfo: Live deltas (announce toggled, people joined/left), so the
//     snapshot doesn't go stale between reconnects.
//
// Read-only IQ queries: Ordinary client behaviour, nothing the tripwire cares
// about. The announce flag is what scope.py uses to keep broadcast groups out of
// the threading pipeline; see shape.go's GroupOut.

import (
	"context"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

// bufGroup is one chat's group metadata on its way to the ingest buffer.
type bufGroup struct {
	chatID string
	g      GroupOut
}

// groupOut maps whatsmeow's GroupInfo to the envelope shape. ParticipantCount is
// authoritative when set. Older servers only fill the Participants slice, so fall
// back to its length rather than reporting a zero-member group.
func groupOut(gi *types.GroupInfo) GroupOut {
	n := gi.ParticipantCount
	if n == 0 {
		n = len(gi.Participants)
	}
	return GroupOut{Name: gi.Name, Announce: gi.IsAnnounce, MemberCount: n}
}

// syncGroups snapshots every joined group. Runs off the event goroutine (it does
// network I/O) and is best-effort: A failure just leaves the previous metadata in
// place, and the next connect retries.
func syncGroups(ctx context.Context, client *whatsmeow.Client, groupCh chan<- bufGroup) {
	groups, err := client.GetJoinedGroups(ctx)
	if err != nil {
		logf("group sync: %v", err)
		return
	}
	n, announce := 0, 0
	for _, gi := range groups {
		chatID := normalizeChatID(gi.JID.ToNonAD().String())
		if skipChat(chatID) {
			continue
		}
		g := groupOut(gi)
		if g.Announce {
			announce++
		}
		send(ctx, groupCh, bufGroup{chatID: chatID, g: g})
		n++
	}
	logf("group sync: forwarded %d groups (%d announce-only)", n, announce)
}

// handleGroupInfo forwards a live group change. The event carries only the fields
// that changed, so anything else would have to be guessed: Re-fetch the group
// instead and forward a complete, current snapshot. Only the changes we actually
// store (announce, membership) are worth a round trip.
func handleGroupInfo(ctx context.Context, client *whatsmeow.Client, groupCh chan<- bufGroup, e *events.GroupInfo) {
	if e.Announce == nil && e.Name == nil && len(e.Join) == 0 && len(e.Leave) == 0 {
		return
	}
	chatID := normalizeChatID(e.JID.ToNonAD().String())
	if skipChat(chatID) {
		return
	}
	gi, err := client.GetGroupInfo(ctx, e.JID)
	if err != nil {
		logf("group info refresh for %s: %v", chatID, err)
		return
	}
	send(ctx, groupCh, bufGroup{chatID: chatID, g: groupOut(gi)})
}

// handleJoinedGroup forwards a group we just created or were added to. Until this,
// group metadata arrived only from syncGroups at connect, so a group made after
// the last reconnect had no name at all and the app showed its raw JID until the
// bridge next restarted (2026-08-26). The event embeds the full GroupInfo, so
// unlike handleGroupInfo this needs no round trip.
func handleJoinedGroup(ctx context.Context, groupCh chan<- bufGroup, e *events.JoinedGroup) {
	chatID := normalizeChatID(e.JID.ToNonAD().String())
	if skipChat(chatID) {
		return
	}
	send(ctx, groupCh, bufGroup{chatID: chatID, g: groupOut(&e.GroupInfo)})
}
