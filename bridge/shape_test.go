package main

import (
	"context"
	"strings"
	"testing"
	"time"

	"go.mau.fi/whatsmeow/proto/waCommon"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"
)

func TestNormalizeChatID(t *testing.T) {
	cases := map[string]string{
		"41791234567@c.us":           "41791234567@s.whatsapp.net", // WA-Web user form folded
		"41791234567@s.whatsapp.net": "41791234567@s.whatsapp.net", // already canonical
		"120363000000000000@g.us":    "120363000000000000@g.us",    // group passthrough
		"123456@lid":                 "123456@lid",                 // lid passthrough
	}
	for in, want := range cases {
		if got := normalizeChatID(in); got != want {
			t.Errorf("normalizeChatID(%q) = %q, want %q", in, got, want)
		}
	}
}

func TestSkipChat(t *testing.T) {
	skip := []string{"status@broadcast", "1203@broadcast", "abc@newsletter", "x@status"}
	keep := []string{"4179@s.whatsapp.net", "12@g.us", "9@lid"}
	for _, s := range skip {
		if !skipChat(s) {
			t.Errorf("skipChat(%q) = false, want true", s)
		}
	}
	for _, k := range keep {
		if skipChat(k) {
			t.Errorf("skipChat(%q) = true, want false", k)
		}
	}
}

func TestBuildOutMsg_Text(t *testing.T) {
	out, ok := buildOutMsg("KEY1", false, false, "", "", 1700000000, content{kind: "chat", text: "hello"})
	if !ok {
		t.Fatal("expected ok")
	}
	if out.Media || out.Meta || out.Sticker {
		t.Errorf("text msg flagged media/meta/sticker: %+v", out)
	}
	if out.MessageType != 0 {
		t.Errorf("text message_type = %d, want 0", out.MessageType)
	}
	if out.Data == nil || *out.Data != "hello" {
		t.Errorf("Data = %v, want hello", out.Data)
	}
	if out.Caption != nil || out.Sender != nil || out.Reply != nil {
		t.Errorf("unexpected non-nil fields: %+v", out)
	}
}

func TestBuildOutMsg_GroupSender(t *testing.T) {
	// Group + incoming -> sender name set.
	out, _ := buildOutMsg("K", false, true, "Alex", "", 1, content{kind: "chat", text: "hi"})
	if out.Sender == nil || *out.Sender != "Alex" {
		t.Errorf("group sender = %v, want Alex", out.Sender)
	}
	// From-me in a group -> sender stays nil (UI shows "You").
	out, _ = buildOutMsg("K", true, true, "Alex", "", 1, content{kind: "chat", text: "hi"})
	if out.Sender != nil {
		t.Errorf("from-me sender = %v, want nil", out.Sender)
	}
	// 1:1 incoming -> sender nil (chat title is the sender).
	out, _ = buildOutMsg("K", false, false, "Alex", "", 1, content{kind: "chat", text: "hi"})
	if out.Sender != nil {
		t.Errorf("1:1 sender = %v, want nil", out.Sender)
	}
}

func TestBuildOutMsg_Media(t *testing.T) {
	out, ok := buildOutMsg("K", false, false, "", "", 1, content{
		kind: "image", caption: "look", mime: "image/jpeg", quotedID: "Q1",
	})
	if !ok {
		t.Fatal("expected ok")
	}
	if !out.Media {
		t.Error("image not flagged media")
	}
	if out.Data != nil {
		t.Errorf("media Data = %v, want nil (bytes stay on phone path)", out.Data)
	}
	if out.Caption == nil || *out.Caption != "look" {
		t.Errorf("Caption = %v, want look", out.Caption)
	}
	if out.Mime == nil || *out.Mime != "image/jpeg" {
		t.Errorf("Mime = %v", out.Mime)
	}
	if out.Reply == nil || *out.Reply != "Q1" {
		t.Errorf("Reply = %v, want Q1", out.Reply)
	}
	if out.MessageType != 1 {
		t.Errorf("image message_type = %d, want 1", out.MessageType)
	}
}

func TestBuildOutMsg_PTTvsAudiovsSticker(t *testing.T) {
	if out, _ := buildOutMsg("K", false, false, "", "", 1, content{kind: "ptt"}); out.MessageType != 2 {
		t.Errorf("ptt type = %d, want 2", out.MessageType)
	}
	if out, _ := buildOutMsg("K", false, false, "", "", 1, content{kind: "audio"}); out.MessageType != 3 {
		t.Errorf("audio type = %d, want 3", out.MessageType)
	}
	out, _ := buildOutMsg("K", false, false, "", "", 1, content{kind: "sticker"})
	if !out.Sticker || !out.Media || out.MessageType != 1 {
		t.Errorf("sticker flags wrong: %+v", out)
	}
}

func TestBuildOutMsg_Revoked(t *testing.T) {
	out, ok := buildOutMsg("K", false, false, "", "", 1, content{kind: "revoked"})
	if !ok {
		t.Fatal("expected ok")
	}
	if !out.Meta {
		t.Error("revoked not flagged meta")
	}
	if out.Media || out.Data != nil || out.Caption != nil {
		t.Errorf("revoked carried content: %+v", out)
	}
}

func TestBuildOutMsg_Skips(t *testing.T) {
	if _, ok := buildOutMsg("", false, false, "", "", 1, content{kind: "chat", text: "x"}); ok {
		t.Error("empty key_id should be skipped")
	}
	if _, ok := buildOutMsg("K", false, false, "", "", 1, content{kind: ""}); ok {
		t.Error("empty kind (reaction/receipt/etc.) should be skipped")
	}
}

func TestMsgMapKey(t *testing.T) {
	if got := msgMapKey(OutMsg{KeyID: "abc", FromMe: false}); got != "0:abc" {
		t.Errorf("msgMapKey incoming = %q, want 0:abc", got)
	}
	if got := msgMapKey(OutMsg{KeyID: "abc", FromMe: true}); got != "1:abc" {
		t.Errorf("msgMapKey from-me = %q, want 1:abc", got)
	}
}

func TestClassify(t *testing.T) {
	// plain text
	if c := classify(&waE2E.Message{Conversation: proto.String("hey")}); c.kind != "chat" || c.text != "hey" {
		t.Errorf("conversation classify = %+v", c)
	}
	// extended text with a quote
	ext := &waE2E.Message{ExtendedTextMessage: &waE2E.ExtendedTextMessage{
		Text:        proto.String("re"),
		ContextInfo: &waE2E.ContextInfo{StanzaID: proto.String("QID")},
	}}
	if c := classify(ext); c.kind != "chat" || c.text != "re" || c.quotedID != "QID" {
		t.Errorf("extended classify = %+v", c)
	}
	// image with caption + mime
	img := &waE2E.Message{ImageMessage: &waE2E.ImageMessage{
		Caption:  proto.String("cap"),
		Mimetype: proto.String("image/webp"),
	}}
	if c := classify(img); c.kind != "image" || c.caption != "cap" || c.mime != "image/webp" {
		t.Errorf("image classify = %+v", c)
	}
	// voice note (ptt)
	ptt := &waE2E.Message{AudioMessage: &waE2E.AudioMessage{PTT: proto.Bool(true)}}
	if c := classify(ptt); c.kind != "ptt" {
		t.Errorf("ptt classify = %+v", c)
	}
	// revoke
	rev := &waE2E.Message{ProtocolMessage: &waE2E.ProtocolMessage{
		Type: waE2E.ProtocolMessage_REVOKE.Enum(),
		Key:  &waCommon.MessageKey{ID: proto.String("GONE")},
	}}
	if c := classify(rev); c.kind != "revoked" || c.editOf != "GONE" {
		t.Errorf("revoke classify = %+v", c)
	}
	// a bare protocol message that ISN'T a revoke -> skip (kind "")
	appState := &waE2E.Message{ProtocolMessage: &waE2E.ProtocolMessage{
		Type: waE2E.ProtocolMessage_APP_STATE_SYNC_KEY_SHARE.Enum(),
	}}
	if c := classify(appState); c.kind != "" {
		t.Errorf("non-revoke protocol classify = %+v, want skip", c)
	}
	// reaction / unknown -> skip
	if c := classify(&waE2E.Message{}); c.kind != "" {
		t.Errorf("empty message classify = %+v, want skip", c)
	}
}

func TestShapeReaction(t *testing.T) {
	info := types.MessageInfo{
		MessageSource: types.MessageSource{
			Chat:   types.NewJID("4179", types.DefaultUserServer),
			Sender: types.NewJID("4188", types.DefaultUserServer),
		},
		ID:        "RID",
		Timestamp: time.Unix(1700000000, 0),
	}
	react := &waE2E.Message{ReactionMessage: &waE2E.ReactionMessage{
		Key:               &waCommon.MessageKey{ID: proto.String("TARGET")},
		Text:              proto.String("👍"),
		SenderTimestampMS: proto.Int64(1700000123000),
	}}
	r, ok := shapeReaction(info, react)
	if !ok {
		t.Fatal("expected a reaction")
	}
	if r.TargetStanzaID != "TARGET" || r.Emoji != "👍" {
		t.Errorf("target/emoji wrong: %+v", r)
	}
	if r.Actor != "4188@s.whatsapp.net" || r.ChatID != "4179@s.whatsapp.net" {
		t.Errorf("actor/chat wrong: %+v", r)
	}
	if r.Timestamp != 1700000123 { // sender ms/1000 wins over envelope time
		t.Errorf("ts = %d, want 1700000123", r.Timestamp)
	}

	// A non-reaction message shapes to ok=false (goes down the message path).
	if _, ok := shapeReaction(info, &waE2E.Message{Conversation: proto.String("hi")}); ok {
		t.Error("non-reaction should not shape as a reaction")
	}
	// A reaction with no target id can't be addressed -> skip.
	noID := &waE2E.Message{ReactionMessage: &waE2E.ReactionMessage{Text: proto.String("👍")}}
	if _, ok := shapeReaction(info, noID); ok {
		t.Error("reaction without target id should skip")
	}
	// A removal (empty emoji) still shapes, carrying Emoji "".
	rm := &waE2E.Message{ReactionMessage: &waE2E.ReactionMessage{
		Key: &waCommon.MessageKey{ID: proto.String("T2")}, Text: proto.String(""),
	}}
	if got, ok := shapeReaction(info, rm); !ok || got.Emoji != "" {
		t.Errorf("removal reaction = %+v ok=%v, want ok with empty emoji", got, ok)
	}
}

// The attachment-less kinds used to fall through classify() and be dropped
// entirely: No row at all, for messages the phone backup keeps. Each must now
// produce readable conversation text.
func TestClassifyTextOnlyKinds(t *testing.T) {
	cases := []struct {
		name string
		msg  *waE2E.Message
		want string
	}{
		{"location with a name", &waE2E.Message{LocationMessage: &waE2E.LocationMessage{
			Name: proto.String("Central Station"), Address: proto.String("1 Example Street, 1234 Sämpletown"),
			DegreesLatitude: proto.Float64(12.3456), DegreesLongitude: proto.Float64(65.4321)}},
			"Central Station: 1 Example Street, 1234 Sämpletown"},
		{"bare coordinates", &waE2E.Message{LocationMessage: &waE2E.LocationMessage{
			DegreesLatitude: proto.Float64(12.3456), DegreesLongitude: proto.Float64(65.4321)}},
			"Location: 12.345600, 65.432100"},
		{"contact card", &waE2E.Message{ContactMessage: &waE2E.ContactMessage{
			DisplayName: proto.String("Alex"),
			Vcard:       proto.String("BEGIN:VCARD\nFN:Alex\nEND:VCARD")}},
			"Contact: Alex"},
		{"poll", &waE2E.Message{PollCreationMessageV3: &waE2E.PollCreationMessage{
			Name: proto.String("Pizza or pasta?"),
			Options: []*waE2E.PollCreationMessage_Option{
				{OptionName: proto.String("Pizza")}, {OptionName: proto.String("Pasta")}}}},
			"Poll: Pizza or pasta?\n- Pizza\n- Pasta"},
		{"poll v5", &waE2E.Message{PollCreationMessageV5: &waE2E.PollCreationMessage{
			Name: proto.String("Wann?")}}, "Poll: Wann?"},
		{"poll v6", &waE2E.Message{PollCreationMessageV6: &waE2E.PollCreationMessage{
			Name: proto.String("Wann?")}}, "Poll: Wann?"},
		{"poll v4 wrapper", &waE2E.Message{PollCreationMessageV4: &waE2E.FutureProofMessage{
			Message: &waE2E.Message{PollCreationMessage: &waE2E.PollCreationMessage{
				Name: proto.String("Wann?")}}}}, "Poll: Wann?"},
		{"group invite", &waE2E.Message{GroupInviteMessage: &waE2E.GroupInviteMessage{
			GroupName: proto.String("Hiking"), Caption: proto.String("join us")}},
			"Group invite: Hiking, join us"},
	}
	for _, c := range cases {
		got := classify(c.msg)
		if got.kind != "chat" {
			t.Errorf("%s: kind = %q, want chat", c.name, got.kind)
		}
		if got.text != c.want {
			t.Errorf("%s: text = %q, want %q", c.name, got.text, c.want)
		}
	}
}

// The vCard body must NOT reach the archive: It would fill full-text search with
// vCard syntax, and the readable part is the name.
func TestClassifyContactDropsVcardBody(t *testing.T) {
	c := classify(&waE2E.Message{ContactMessage: &waE2E.ContactMessage{
		DisplayName: proto.String("Alex"),
		Vcard:       proto.String("BEGIN:VCARD\nTEL:+41790000000\nEND:VCARD")}})
	if strings.Contains(c.text, "VCARD") || strings.Contains(c.text, "TEL:") {
		t.Errorf("vCard body leaked into the archived text: %q", c.text)
	}
}

// An edit must re-address itself to the message it replaces, so the server's
// upsert rewrites that row instead of appending a second one.
func TestClassifyEditRetargets(t *testing.T) {
	edit := &waE2E.Message{ProtocolMessage: &waE2E.ProtocolMessage{
		Type: waE2E.ProtocolMessage_MESSAGE_EDIT.Enum(),
		Key:  &waCommon.MessageKey{ID: proto.String("ORIGINAL_KEY")},
		EditedMessage: &waE2E.Message{
			ExtendedTextMessage: &waE2E.ExtendedTextMessage{Text: proto.String("fixed typo")}},
	}}
	c := classify(edit)
	if c.editOf != "ORIGINAL_KEY" || c.text != "fixed typo" {
		t.Fatalf("classify(edit) = %+v, want editOf=ORIGINAL_KEY text='fixed typo'", c)
	}
	out, ok := buildOutMsg("EDIT_OWN_KEY", false, true, "Alex", "41790@s.whatsapp.net", 1700, c)
	if !ok {
		t.Fatal("buildOutMsg(edit) skipped")
	}
	if out.KeyID != "ORIGINAL_KEY" {
		t.Errorf("KeyID = %q, want ORIGINAL_KEY (the edit must not create its own row)", out.KeyID)
	}
	if out.Data == nil || *out.Data != "fixed typo" {
		t.Errorf("Data = %v, want 'fixed typo'", out.Data)
	}
}

// A decrypted secret edit must land on its target like a plain edit, whether
// the payload is the new content or already a protocol edit.
func TestSecretEditRetargets(t *testing.T) {
	enc := &waE2E.SecretEncryptedMessage{
		TargetMessageKey: &waCommon.MessageKey{ID: proto.String("ORIGINAL_KEY")},
		SecretEncType:    waE2E.SecretEncryptedMessage_MESSAGE_EDIT.Enum(),
	}
	text := &waE2E.Message{Conversation: proto.String("fixed typo")}
	wrapped := &waE2E.Message{ProtocolMessage: &waE2E.ProtocolMessage{
		Type: waE2E.ProtocolMessage_MESSAGE_EDIT.Enum(),
		Key:  &waCommon.MessageKey{ID: proto.String("ORIGINAL_KEY")}, EditedMessage: text,
	}}
	for _, plain := range []*waE2E.Message{text, wrapped} {
		c := classify(secretEdit(enc, plain))
		if c.editOf != "ORIGINAL_KEY" || c.text != "fixed typo" {
			t.Errorf("classify(secretEdit(%v)) = %+v, want editOf=ORIGINAL_KEY text='fixed typo'", plain, c)
		}
	}
}

// A revoke must land on the deleted message's row, under that message's own
// from_me: Here an admin (not us) deletes a message we sent.
func TestClassifyRevokeRetargets(t *testing.T) {
	rev := &waE2E.Message{ProtocolMessage: &waE2E.ProtocolMessage{
		Type: waE2E.ProtocolMessage_REVOKE.Enum(),
		Key:  &waCommon.MessageKey{ID: proto.String("MINE"), FromMe: proto.Bool(true)},
	}}
	out, ok := buildOutMsg("REVOKE_OWN_KEY", false, true, "Admin", "41790@s.whatsapp.net", 1700, classify(rev))
	if !ok {
		t.Fatal("buildOutMsg(revoke) skipped")
	}
	if out.KeyID != "MINE" || !out.FromMe || !out.Meta {
		t.Errorf("revoke = %+v, want KeyID=MINE FromMe Meta", out)
	}
	noKey := &waE2E.Message{ProtocolMessage: &waE2E.ProtocolMessage{
		Type: waE2E.ProtocolMessage_REVOKE.Enum(),
	}}
	if c := classify(noKey); c.kind != "" {
		t.Errorf("revoke without target = %+v, want skip", c)
	}
}

// An edit with nothing usable inside must be skipped, not turned into an empty
// row that overwrites the original's text.
func TestClassifyEmptyEditSkipped(t *testing.T) {
	for _, m := range []*waE2E.Message{
		{ProtocolMessage: &waE2E.ProtocolMessage{ // no target key
			Type:          waE2E.ProtocolMessage_MESSAGE_EDIT.Enum(),
			EditedMessage: &waE2E.Message{Conversation: proto.String("hi")}}},
		{ProtocolMessage: &waE2E.ProtocolMessage{ // no replacement content
			Type: waE2E.ProtocolMessage_MESSAGE_EDIT.Enum(),
			Key:  &waCommon.MessageKey{ID: proto.String("K")}}},
	} {
		if c := classify(m); c.kind != "" {
			t.Errorf("classify(%v) = %+v, want skip", m, c)
		}
	}
}

func TestGroupOut(t *testing.T) {
	// ParticipantCount is authoritative when set.
	gi := &types.GroupInfo{ParticipantCount: 1028}
	gi.Name = "ISA | Swiss Career & Tech News"
	gi.IsAnnounce = true
	if g := groupOut(gi); !g.Announce || g.MemberCount != 1028 || g.Name != gi.Name {
		t.Errorf("groupOut = %+v, want announce=true members=1028", g)
	}
	// Older servers fill only the slice. Reporting 0 members would look like an
	// empty group and wipe a known count on the server's COALESCE.
	gi2 := &types.GroupInfo{Participants: []types.GroupParticipant{{}, {}, {}}}
	if g := groupOut(gi2); g.MemberCount != 3 || g.Announce {
		t.Errorf("groupOut(slice-only) = %+v, want members=3 announce=false", g)
	}
}

func TestUnwrapUnknownWrapper(t *testing.T) {
	voice := &waE2E.Message{AssociatedChildMessage: &waE2E.FutureProofMessage{
		Message: &waE2E.Message{AudioMessage: &waE2E.AudioMessage{PTT: proto.Bool(true)}}}}
	if c := classify(unwrapUnknown(voice)); c.kind != "ptt" {
		t.Errorf("wrapped voice note classify = %+v, want ptt", c)
	}
	plain := &waE2E.Message{Conversation: proto.String("hey")}
	if unwrapUnknown(plain) != plain {
		t.Error("a known message must pass through unchanged")
	}
}

func TestMediaCopyOf(t *testing.T) {
	assoc := func(typ waE2E.MessageAssociation_AssociationType) *waE2E.MessageContextInfo {
		return &waE2E.MessageContextInfo{MessageAssociation: &waE2E.MessageAssociation{
			AssociationType: typ.Enum(), ParentMessageKey: &waCommon.MessageKey{ID: proto.String("PARENT")}}}
	}
	wrap := func(info *waE2E.MessageContextInfo, inner *waE2E.Message) *waE2E.Message {
		return &waE2E.Message{MessageContextInfo: info,
			AssociatedChildMessage: &waE2E.FutureProofMessage{Message: inner}}
	}
	photo := &waE2E.Message{ImageMessage: &waE2E.ImageMessage{}}
	clip := &waE2E.Message{VideoMessage: &waE2E.VideoMessage{}}
	voice := &waE2E.Message{AudioMessage: &waE2E.AudioMessage{PTT: proto.Bool(true)}}

	hd := wrap(assoc(waE2E.MessageAssociation_HD_IMAGE_DUAL_UPLOAD), photo)
	if c := mediaCopyOf(hd); c == nil || c.parentID != "PARENT" || !c.isImage {
		t.Errorf("HD photo = %+v, want an image copy of PARENT", c)
	}
	motion := wrap(assoc(waE2E.MessageAssociation_MOTION_PHOTO), clip)
	if c := mediaCopyOf(motion); c == nil || c.isImage {
		t.Errorf("live photo clip = %+v, want a copy that is no image", c)
	}
	paired := &waE2E.Message{ImageMessage: &waE2E.ImageMessage{ContextInfo: &waE2E.ContextInfo{
		PairedMediaType: waE2E.ContextInfo_HD_IMAGE_CHILD.Enum()}}}
	if mediaCopyOf(wrap(nil, paired)) == nil {
		t.Error("a paired type alone must mark a copy")
	}
	first := &waE2E.Message{ImageMessage: &waE2E.ImageMessage{ContextInfo: &waE2E.ContextInfo{
		PairedMediaType: waE2E.ContextInfo_SD_IMAGE_PARENT.Enum()}}}
	album := &waE2E.Message{ImageMessage: photo.ImageMessage,
		MessageContextInfo: assoc(waE2E.MessageAssociation_MEDIA_ALBUM)}
	for _, m := range []*waE2E.Message{photo, first, album, wrap(nil, voice)} {
		if c := mediaCopyOf(m); c != nil {
			t.Errorf("mediaCopyOf(%v) = %+v, want nil", m, c)
		}
	}
}

// The HD copy brings bytes for the first photo and no message of its own.
func TestHandleMessageMediaCopy(t *testing.T) {
	event := func(typ waE2E.MessageAssociation_AssociationType, inner *waE2E.Message) *events.Message {
		return &events.Message{
			Info: types.MessageInfo{ID: "CHILD", MessageSource: types.MessageSource{
				Chat: types.NewJID("41000000000", types.DefaultUserServer)}},
			Message: &waE2E.Message{
				MessageContextInfo: &waE2E.MessageContextInfo{MessageAssociation: &waE2E.MessageAssociation{
					AssociationType: typ.Enum(), ParentMessageKey: &waCommon.MessageKey{ID: proto.String("PARENT")}}},
				AssociatedChildMessage: &waE2E.FutureProofMessage{Message: inner}}}
	}
	msgCh, mediaCh := make(chan bufMsg, 2), make(chan mediaJob, 2)
	handleMessage(context.Background(), msgCh, nil, mediaCh, event(
		waE2E.MessageAssociation_HD_IMAGE_DUAL_UPLOAD, &waE2E.Message{ImageMessage: &waE2E.ImageMessage{}}))
	if len(msgCh) != 0 || len(mediaCh) != 1 {
		t.Fatalf("HD photo: %d messages and %d media jobs, want 0 and 1", len(msgCh), len(mediaCh))
	}
	if j := <-mediaCh; j.keyID != "PARENT" || !j.replace {
		t.Errorf("job = %+v, want a replacement for PARENT", j)
	}
	handleMessage(context.Background(), msgCh, nil, mediaCh, event(
		waE2E.MessageAssociation_MOTION_PHOTO, &waE2E.Message{VideoMessage: &waE2E.VideoMessage{}}))
	if len(msgCh) != 0 || len(mediaCh) != 0 {
		t.Errorf("live photo clip: %d messages and %d media jobs, want none", len(msgCh), len(mediaCh))
	}
}

func TestUnknownMessageGetsPlaceholder(t *testing.T) {
	info := types.MessageInfo{
		MessageSource: types.MessageSource{Chat: types.NewJID("41000000000", types.DefaultUserServer)},
		ID:            "UNK1", Timestamp: time.Unix(1000, 0),
	}
	unknown := &waE2E.Message{
		PaymentInviteMessage: &waE2E.PaymentInviteMessage{},
		MessageContextInfo:   &waE2E.MessageContextInfo{},
	}
	_, out, ok := shapeMessage(info, unknown)
	if !ok || out.Data == nil || !strings.Contains(*out.Data, "(paymentInviteMessage)") {
		t.Errorf("unknown message shaped = %+v, %v, want a placeholder naming the field", out, ok)
	}
	// Keys, votes and album headers alone are no message: Still skipped, no
	// placeholder. An album's pictures arrive as their own messages (#32).
	for _, m := range []*waE2E.Message{
		{AlbumMessage: &waE2E.AlbumMessage{}, MessageContextInfo: &waE2E.MessageContextInfo{}},
		{SenderKeyDistributionMessage: &waE2E.SenderKeyDistributionMessage{}},
		{PollUpdateMessage: &waE2E.PollUpdateMessage{}, MessageContextInfo: &waE2E.MessageContextInfo{}},
		{ProtocolMessage: &waE2E.ProtocolMessage{Type: waE2E.ProtocolMessage_APP_STATE_SYNC_KEY_SHARE.Enum()}},
	} {
		if _, out, ok := shapeMessage(info, m); ok {
			t.Errorf("no-content message %v shaped = %+v, want skip", m, out)
		}
	}
}

func TestRoundVideoNoteIsVideo(t *testing.T) {
	ptv := &waE2E.Message{PtvMessage: &waE2E.VideoMessage{
		Mimetype: proto.String("video/mp4"), Seconds: proto.Uint32(7)}}
	if c := classify(ptv); c.kind != "video" || c.mime != "video/mp4" || c.seconds != 7 {
		t.Errorf("ptv classify = %+v, want video", c)
	}
	if dl, mime, _ := downloadableMedia(ptv); dl == nil || mime != "video/mp4" {
		t.Errorf("ptv downloadableMedia = %v, %q, want the video", dl, mime)
	}
}
