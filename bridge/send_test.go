package main

import (
	"context"
	"regexp"
	"testing"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/types"
)

func TestDerivedMsgID(t *testing.T) {
	a := derivedMsgID("action-1")
	if a != derivedMsgID("action-1") {
		t.Fatal("derivedMsgID not deterministic")
	}
	if a == derivedMsgID("action-2") {
		t.Fatal("distinct actions collided")
	}
	if !regexp.MustCompile(`^[0-9A-F]{32}$`).MatchString(string(a)) {
		t.Fatalf("id %q is not 32 uppercase hex chars", a)
	}
	// The web app derives the same id to find the row its send became
	// (web/src/lib/useSend.ts waIdOf). A prod action ID, pinned.
	got := derivedMsgID("c9c08644-25f0-4dc7-8454-a1471118d030-00")
	if want := types.MessageID("5BFC9996BC6ECBDD5D9052C9AC57A606"); got != want {
		t.Fatalf("derivedMsgID = %s, want %s: Update waIdOf too", got, want)
	}
}

func ptrI(i int) *int       { return &i }
func ptrS(s string) *string { return &s }

func TestResolveParticipant(t *testing.T) {
	own := types.NewJID("49me", types.DefaultUserServer)
	oneToOne := types.NewJID("49them", types.DefaultUserServer)
	group := types.NewJID("120363", types.GroupServer)

	// from_me → our own JID, regardless of chat type
	p, err := resolveParticipant(group, sendAction{TargetFromMe: ptrI(1)}, own)
	if err != nil || p.User != "49me" {
		t.Fatalf("from_me: got %v %v", p, err)
	}

	// group with a recovered author JID → that author
	p, err = resolveParticipant(group,
		sendAction{TargetParticipant: ptrS("49111@s.whatsapp.net")}, own)
	if err != nil || p.User != "49111" {
		t.Fatalf("group author: got %v %v", p, err)
	}

	// 1:1 with no author → the chat itself
	p, err = resolveParticipant(oneToOne, sendAction{}, own)
	if err != nil || p.User != "49them" {
		t.Fatalf("1:1: got %v %v", p, err)
	}

	// group with no author JID → unresolvable (error, so it acks as a skip)
	if _, err = resolveParticipant(group, sendAction{}, own); err == nil {
		t.Fatal("group without sender_jid should be unresolvable")
	}
}

func TestBuildMessageText(t *testing.T) {
	s := &Sender{}
	chat := types.NewJID("49them", types.DefaultUserServer)
	m, _, err := s.buildMessage(context.Background(),
		sendAction{Kind: "text", Body: "hi there"}, chat)
	if err != nil {
		t.Fatal(err)
	}
	if m.GetConversation() != "hi there" {
		t.Fatalf("text body wrong: %q", m.GetConversation())
	}
}

// reingest of a text/reply send must push a from-me chat message onto msgCh,
// keyed by the server-assigned id, with a reply carrying its quoted target. (The
// react path needs a live client for Store.ID and is covered by a live test.)
func TestReingestTextAndReply(t *testing.T) {
	msgCh := make(chan bufMsg, 2)
	s := &Sender{msgCh: msgCh} // nil client: The text/reply path never touches it
	chat := types.NewJID("49them", types.DefaultUserServer)
	resp := whatsmeow.SendResponse{ID: "ABC123", Timestamp: time.Unix(1700000000, 0)}

	s.reingest(context.Background(), sendAction{Kind: "text", Body: "hi there"}, chat, resp)
	m := <-msgCh
	if m.chatID != "49them@s.whatsapp.net" || m.isGroup {
		t.Fatalf("text chat wrong: %q group=%v", m.chatID, m.isGroup)
	}
	if !m.msg.FromMe || m.msg.KeyID != "ABC123" || m.msg.Data == nil || *m.msg.Data != "hi there" {
		t.Fatalf("text msg wrong: %+v", m.msg)
	}
	if m.msg.Reply != nil {
		t.Fatalf("plain text should carry no reply target: %v", *m.msg.Reply)
	}

	s.reingest(context.Background(),
		sendAction{Kind: "reply", Body: "sure", TargetStanzaID: ptrS("TARGET99")}, chat, resp)
	m = <-msgCh
	if m.msg.Reply == nil || *m.msg.Reply != "TARGET99" {
		t.Fatalf("reply should quote its target: %+v", m.msg)
	}
	if m.msg.Data == nil || *m.msg.Data != "sure" {
		t.Fatalf("reply body wrong: %+v", m.msg)
	}
}

func TestBuildMessageReplyNeedsStanza(t *testing.T) {
	s := &Sender{} // nil client is fine: The guard returns before any client use
	chat := types.NewJID("49them", types.DefaultUserServer)
	if _, _, err := s.buildMessage(context.Background(),
		sendAction{Kind: "reply", Body: "x"}, chat); err == nil {
		t.Fatal("reply without stanza id should error")
	}
	if _, _, err := s.buildMessage(context.Background(),
		sendAction{Kind: "react", Body: "👍"}, chat); err == nil {
		t.Fatal("react without stanza id should error")
	}
	if _, _, err := s.buildMessage(context.Background(),
		sendAction{Kind: "edit", Body: "x"}, chat); err == nil {
		t.Fatal("edit without stanza id should error")
	}
}

// An edit re-ingests against the message it REPLACES, not as a new one: The
// server dedups on key_id, so keying it at the target rewrites that row's text
// where it stands (see buildOutMsg). Getting this wrong appends the corrected
// text as a second bubble and leaves the original untouched.
func TestReingestEditRewritesTheTarget(t *testing.T) {
	msgCh := make(chan bufMsg, 1)
	s := &Sender{msgCh: msgCh}
	chat := types.NewJID("49them", types.DefaultUserServer)
	resp := whatsmeow.SendResponse{ID: "EDITSTANZA", Timestamp: time.Unix(1700000000, 0)}

	s.reingest(context.Background(),
		sendAction{Kind: "edit", Body: "fixed typo", TargetStanzaID: ptrS("TARGET99")},
		chat, resp)
	m := <-msgCh
	if m.msg.KeyID != "TARGET99" {
		t.Fatalf("edit should be keyed at its target, got %q", m.msg.KeyID)
	}
	if m.msg.Data == nil || *m.msg.Data != "fixed typo" {
		t.Fatalf("edit body wrong: %+v", m.msg)
	}
	if m.msg.Reply != nil {
		t.Fatalf("an edit is not a reply: %v", *m.msg.Reply)
	}
}

// An image send re-ingests as MEDIA with a caption, not as a chat message whose
// text happens to be the caption: The app renders the two differently, and a
// picture filed as text is a bubble with no picture in it.
func TestReingestImageIsMedia(t *testing.T) {
	msgCh := make(chan bufMsg, 1)
	s := &Sender{msgCh: msgCh} // nil client: The image reingest never touches it
	chat := types.NewJID("120363", types.GroupServer)
	resp := whatsmeow.SendResponse{ID: "IMG1", Timestamp: time.Unix(1700000000, 0)}

	s.reingest(context.Background(), sendAction{
		Kind: "image", Body: "on the way", MediaMime: "image/jpeg",
		TargetStanzaID: ptrS("TARGET99"),
	}, chat, resp)

	m := <-msgCh
	if !m.msg.Media {
		t.Fatalf("an image send must be media: %+v", m.msg)
	}
	if m.msg.KeyID != "IMG1" || !m.msg.FromMe {
		t.Fatalf("image keyed wrong: %+v", m.msg)
	}
	if m.msg.Caption == nil || *m.msg.Caption != "on the way" {
		t.Fatalf("caption should be the composer text: %+v", m.msg)
	}
	if m.msg.Reply == nil || *m.msg.Reply != "TARGET99" {
		t.Fatalf("an image reply should quote its target: %+v", m.msg)
	}
}

// A mention needs the digits in the text AND the JIDs beside them: A WhatsApp
// client draws the name off the ContextInfo, not off the text. And a plain
// Conversation carries no ContextInfo at all, so a mentioning text message has
// to go out as an ExtendedTextMessage instead.
func TestMentionContext(t *testing.T) {
	if ci := mentionContext(sendAction{}); ci != nil {
		t.Fatalf("no mentions should mean no ContextInfo, got %v", ci)
	}
	ci := mentionContext(sendAction{Mentions: []string{"49111@lid"}})
	if ci == nil || len(ci.GetMentionedJID()) != 1 ||
		ci.GetMentionedJID()[0] != "49111@lid" {
		t.Fatalf("mentioned jid not carried: %v", ci)
	}
}

func TestBuildTextCarriesMentions(t *testing.T) {
	s := &Sender{}
	chat := types.NewJID("120363", types.GroupServer)

	plain, _, err := s.buildMessage(context.Background(),
		sendAction{Kind: "text", Body: "hi"}, chat)
	if err != nil || plain.GetConversation() != "hi" {
		t.Fatalf("plain text: got %v %v", plain, err)
	}

	msg, _, err := s.buildMessage(context.Background(),
		sendAction{Kind: "text", Body: "@49111 hi", Mentions: []string{"49111@lid"}},
		chat)
	if err != nil {
		t.Fatalf("mentioning text: %v", err)
	}
	ext := msg.GetExtendedTextMessage()
	if ext == nil || ext.GetText() != "@49111 hi" {
		t.Fatalf("mentioning text did not become an ExtendedTextMessage: %v", msg)
	}
	if got := ext.GetContextInfo().GetMentionedJID(); len(got) != 1 ||
		got[0] != "49111@lid" {
		t.Fatalf("mentioned jid missing from the sent message: %v", got)
	}
}
