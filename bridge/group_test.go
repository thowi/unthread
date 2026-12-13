package main

import (
	"context"
	"testing"

	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

// A group created after the bridge connected only ever announces itself through
// events.JoinedGroup: syncGroups has already run, and events.GroupInfo carries
// changes to a group we knew about. Without this the chat had no name at all and
// the app showed its raw JID until the next reconnect (2026-08-26).
func TestJoinedGroupForwardsTheName(t *testing.T) {
	jid := types.JID{User: "120363000000000056", Server: types.GroupServer}
	e := &events.JoinedGroup{
		Type: "new",
		GroupInfo: types.GroupInfo{
			JID:              jid,
			GroupName:        types.GroupName{Name: "Sailing"},
			ParticipantCount: 4,
		},
	}
	ch := make(chan bufGroup, 1)
	handleJoinedGroup(context.Background(), ch, e)

	select {
	case got := <-ch:
		if got.chatID != jid.String() {
			t.Errorf("chatID = %q, want %q", got.chatID, jid.String())
		}
		if got.g.Name != "Sailing" || got.g.MemberCount != 4 {
			t.Errorf("group = %+v, want name Sailing / 4 members", got.g)
		}
	default:
		t.Fatal("nothing forwarded")
	}
}

// A group we deliberately ignore must not reach the buffer, same as every other
// capture path.
func TestJoinedGroupHonoursSkip(t *testing.T) {
	jid := types.JID{User: "status", Server: types.BroadcastServer}
	if !skipChat(normalizeChatID(jid.String())) {
		t.Skip("skipChat does not cover this jid; nothing to assert")
	}
	ch := make(chan bufGroup, 1)
	handleJoinedGroup(context.Background(), ch,
		&events.JoinedGroup{GroupInfo: types.GroupInfo{JID: jid}})
	select {
	case got := <-ch:
		t.Errorf("forwarded a skipped chat: %+v", got)
	default:
	}
}
