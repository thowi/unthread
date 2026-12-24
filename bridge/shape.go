package main

// Pure mapping: A decrypted whatsmeow message -> the JID-keyed JSON the VPS
// ingestion endpoint accepts (POST /api/ingest/wa-web). This file is the
// definition of that envelope. It was written to mirror the retired Chrome
// extension's shape.js, and the identity rules below are what that parity left
// behind. They still bind, because the PHONE path dedups against them: The
// server keys every message on (chat_id, from_me, key_id), so a bridge-sourced
// message must produce the same values a normalized phone row does.
//
// The CONTENT goes beyond what a scraped page could see: Edits, group metadata,
// and the attachment-less kinds (location, contact card, poll, event, invite).
// Those ride optional fields the server ignores when absent, so the identity
// contract above is untouched.
//
// Kept free of whatsmeow types where practical (buildOutMsg, normalizeChatID,
// skipChat are pure) so the parity-critical logic is unit-tested without a live
// client: See shape_test.go.

import (
	"fmt"
	"sort"
	"strings"

	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"google.golang.org/protobuf/reflect/protoreflect"
)

// OutMsg is one message in the ingest envelope. JSON tags match the keys
// ingest.py / api.ingest read: For a
// media message `data` is null and `caption` carries any text; for a text message
// `data` is the text. Media BYTES ride a separate request (PUT wa-web/media, see
// media.go) or a later phone backfill: Never this envelope.
type OutMsg struct {
	KeyID       string  `json:"key_id"`
	FromMe      bool    `json:"from_me"`
	Sender      *string `json:"sender"`
	SenderJID   *string `json:"sender_jid,omitempty"` // full author JID (group reply/react participant)
	Timestamp   int64   `json:"timestamp"`
	MessageType int     `json:"message_type"`
	Meta        bool    `json:"meta"`
	Media       bool    `json:"media"`
	Data        *string `json:"data"`
	Caption     *string `json:"caption"`
	Reply       *string `json:"reply"`
	// Beyond the base envelope (all optional, all accepted by
	// ingest.py): The media mime, an explicit sticker flag, and when we saw the
	// message: Our own clock, set only on the live paths (inbound capture and our
	// own confirmed sends), never on a history-sync replay. So on a from-me row it
	// doubles as "the bridge was watching when this was sent", which is what lets
	// server.py tell an un-acked send apart from a message that predates receipt
	// capture entirely. Lands in messages.received_ts.
	Mime              *string `json:"mime,omitempty"`
	Duration          *int    `json:"duration,omitempty"` // audio/video length, seconds
	Sticker           bool    `json:"sticker,omitempty"`
	ReceivedTimestamp *int64  `json:"received_timestamp,omitempty"`
}

// ChatOut is one chat in the envelope. Keyed by the normalized chat id.
type ChatOut struct {
	Name     *string           `json:"name"`
	Type     string            `json:"type"` // "group" | "individual"
	Messages map[string]OutMsg `json:"messages"`
}

// Envelope is the POST body: { chats, contacts?, groups?, settings?, unread? }.
//
//   - `groups`: group metadata (chat_id -> GroupOut), see group.go.
//   - `settings`: WhatsApp's own per-chat mute (chat_id -> SettingsOut), see
//     settings.go.
//   - `unread`: the WhatsApp-native unread snapshot (chat_id -> UnreadOut),
//     sourced honestly from history sync (accurate counts) and live read/unread
//     events (boolean only), see unread.go.
//
// Capture-only. Read-state WRITE-back is the separate mark.go path.
type Envelope struct {
	Chats    map[string]ChatOut     `json:"chats"`
	Contacts []ContactOut           `json:"contacts,omitempty"`
	Groups   map[string]GroupOut    `json:"groups,omitempty"`
	Settings map[string]SettingsOut `json:"settings,omitempty"`
	Unread   map[string]UnreadOut   `json:"unread,omitempty"`
}

// GroupOut is one group's metadata in the envelope's top-level `groups` map.
// Sourced from the protocol (GetJoinedGroups at connect, events.GroupInfo live),
// the phone backup's roster was the only source before, so a member count was as
// stale as the last backup and the announce flag wasn't available at all.
//
// `announce` is WhatsApp's "only admins can send" setting. The app reads it as
// "this chat is a broadcast, not a conversation" and never threads it (scope.py):
// a 1000-member group with three posting admins has no interleaved conversations
// to untangle, so the whole threading pipeline is wasted on it.
type GroupOut struct {
	Name        string `json:"name,omitempty"`
	Announce    bool   `json:"announce"`
	MemberCount int    `json:"member_count"`
}

// UnreadOut is one chat's WhatsApp-native unread snapshot in the envelope's
// top-level `unread` map. unread_count is an accurate number when we have one
// (history sync). A live read/unread event carries only a boolean, so it reports
// count 0 with marked_unread set. The server's _apply_wa_unread projects it onto
// chats.wa_unread_* + messages.wa_unread.
type UnreadOut struct {
	UnreadCount  int  `json:"unread_count"`
	MarkedUnread bool `json:"marked_unread"`
}

// SettingsOut is one chat's WhatsApp-side settings in the envelope's top-level
// `settings` map: Mute and pin. Archive is in the same whatsmeow table and
// nothing in the app has asked for it.
//
// Each field is optional, because a live event carries one setting and must not
// clear the other. A nil is "nothing to say". A zero value is meaningful and must
// be sent: It is what tells the server an unmute (or unpin) happened.
//
// muted_until is unix SECONDS, matching whatsmeow's store rather than the app-state
// wire format (which is millis): 0 = not muted, -1 = muted forever, otherwise the
// second the mute expires.
type SettingsOut struct {
	MutedUntil *int64 `json:"muted_until,omitempty"`
	Pinned     *bool  `json:"pinned,omitempty"`
}

// ContactOut is one contact in the envelope ({jid, name}). The server bares the
// jid to its digit key and upserts with a phone-wins guard.
type ContactOut struct {
	JID  string `json:"jid"`
	Name string `json:"name"`
}

// ReactionOut is one live reaction event, forwarded to POST
// /api/ingest/wa-web/reactions (its own endpoint, not the message envelope: A
// reaction targets another message by wire id and carries no archivable content).
// Emoji == "" means the reactor removed their reaction. Actor is the reactor's
// bared JID: Stable per person, so a re-react overwrites rather than piles up.
// FromMe is what lets the app offer to take a reaction back: The backup path
// records no reactor identity at all, so this is the only source for it.
type ReactionOut struct {
	ChatID         string `json:"chat_id"`
	TargetStanzaID string `json:"target_stanza_id"`
	Actor          string `json:"actor"`
	Emoji          string `json:"emoji"`
	FromMe         bool   `json:"from_me"`
	Timestamp      int64  `json:"ts"`
}

// Store msg "kind" strings, carried over from the WA-Web Store's msg.type.
// Everything not in mediaKinds is treated as text/other.
var mediaKinds = map[string]bool{
	"image": true, "video": true, "audio": true,
	"ptt": true, "document": true, "sticker": true,
}

// typeInt mirrors shape.js TYPE_INT: Coarse WhatsApp message_type ints, close
// enough to the exporter's convention for the pipeline (0=text; media/other are
// flagged via media/meta). Unlisted media falls back to 1.
var typeInt = map[string]int{
	"chat": 0, "image": 1, "ptt": 2, "audio": 3,
	"video": 4, "document": 5, "sticker": 1,
}

// skipSuffixes: chat ids that aren't real conversations, never pushed
// (status, broadcast lists, newsletters).
var skipSuffixes = []string{"@status", "@broadcast", "@newsletter"}

func skipChat(chatID string) bool {
	for _, s := range skipSuffixes {
		if strings.HasSuffix(chatID, s) {
			return true
		}
	}
	return false
}

// normalizeChatID maps a chat id to the iOS/exporter form so the sources dedup
// to the same chat. whatsmeow already addresses users as `<n>@s.whatsapp.net`
// (matching the phone), but we still fold the WA-Web `<n>@c.us` form
// defensively. Groups (`@g.us`) pass
// through. A `@lid` 1:1 chat is resolved to its phone JID upstream by
// resolveChatPN (main.go); one only reaches here, and passes through as `@lid`,
// when that mapping isn't known yet (a backup ingest later reconciles by stanza).
func normalizeChatID(chatID string) string {
	if strings.HasSuffix(chatID, "@c.us") {
		return strings.TrimSuffix(chatID, "@c.us") + "@s.whatsapp.net"
	}
	return chatID
}

// content is the parse result of one waE2E.Message: Which of the message kinds
// it is, plus the fields we forward. kind == "" means "skip" (reaction, receipt,
// protocol non-revoke/non-edit, empty: Nothing to archive).
type content struct {
	kind     string
	text     string
	caption  string
	quotedID string
	mime     string
	// seconds is an audio or video message's length. 0 everywhere else, and 0 is
	// also what WhatsApp sends when it did not state one, so it means "unknown"
	// rather than "zero-length".
	seconds uint32
	// editOf is the key id of the message this content REPLACES: An edit's new
	// text, or a revoke's empty tombstone. Non-empty only for those two
	// ProtocolMessage types. The shaped OutMsg is then keyed by the target so the
	// server's upsert rewrites that row in place rather than adding a second one.
	editOf string
	// targetFromMe is the revoked message's own from_me. It differs from the
	// revoke's when a group admin deletes someone else's message, and the server
	// matches the row on it.
	targetFromMe bool
}

// classify inspects a decrypted message and extracts the one sub-message we
// archive. Order matters only in that at most one of these is set per message.
//
// Kinds with no attachment (location, contact card, poll, event, group invite)
// are rendered to a plain-text body rather than dropped. The phone backup keeps
// them: Dropping them here meant a message that exists in WhatsApp, and will
// exist in the next backup, was simply absent from the live archive.
func classify(m *waE2E.Message) content {
	switch {
	case m.GetConversation() != "":
		return content{kind: "chat", text: m.GetConversation()}
	case m.GetExtendedTextMessage() != nil:
		et := m.GetExtendedTextMessage()
		return content{kind: "chat", text: et.GetText(), quotedID: et.GetContextInfo().GetStanzaID()}
	case m.GetImageMessage() != nil:
		im := m.GetImageMessage()
		return content{kind: "image", caption: im.GetCaption(), quotedID: im.GetContextInfo().GetStanzaID(), mime: im.GetMimetype()}
	case videoOf(m) != nil:
		vm := videoOf(m)
		return content{kind: "video", caption: vm.GetCaption(), quotedID: vm.GetContextInfo().GetStanzaID(), mime: vm.GetMimetype(), seconds: vm.GetSeconds()}
	case m.GetAudioMessage() != nil:
		am := m.GetAudioMessage()
		kind := "audio"
		if am.GetPTT() {
			kind = "ptt"
		}
		return content{kind: kind, quotedID: am.GetContextInfo().GetStanzaID(), mime: am.GetMimetype(), seconds: am.GetSeconds()}
	case m.GetDocumentMessage() != nil:
		dm := m.GetDocumentMessage()
		return content{kind: "document", caption: dm.GetCaption(), quotedID: dm.GetContextInfo().GetStanzaID(), mime: dm.GetMimetype()}
	case m.GetStickerMessage() != nil:
		sm := m.GetStickerMessage()
		return content{kind: "sticker", quotedID: sm.GetContextInfo().GetStanzaID(), mime: sm.GetMimetype()}
	case m.GetLocationMessage() != nil:
		lm := m.GetLocationMessage()
		return content{kind: "chat", text: locationText(lm),
			quotedID: lm.GetContextInfo().GetStanzaID()}
	case m.GetLiveLocationMessage() != nil:
		llm := m.GetLiveLocationMessage()
		return content{kind: "chat",
			text:     joinNonEmpty(": ", "Live location", llm.GetCaption()),
			quotedID: llm.GetContextInfo().GetStanzaID()}
	case m.GetContactMessage() != nil:
		// The vCard body itself is contact data we don't archive anywhere else, and
		// putting it in `text` would fill full-text search with vCard syntax. Keep
		// the readable part, who was shared.
		cm := m.GetContactMessage()
		return content{kind: "chat",
			text:     joinNonEmpty(" ", "Contact:", cm.GetDisplayName()),
			quotedID: cm.GetContextInfo().GetStanzaID()}
	case m.GetContactsArrayMessage() != nil:
		cam := m.GetContactsArrayMessage()
		names := make([]string, 0, len(cam.GetContacts()))
		for _, c := range cam.GetContacts() {
			names = append(names, c.GetDisplayName())
		}
		return content{kind: "chat",
			text:     joinNonEmpty(" ", "Contacts:", strings.Join(names, ", ")),
			quotedID: cam.GetContextInfo().GetStanzaID()}
	case pollCreation(m) != nil:
		pm := pollCreation(m)
		lines := []string{joinNonEmpty(" ", "Poll:", pm.GetName())}
		for _, o := range pm.GetOptions() {
			lines = append(lines, "- "+o.GetOptionName())
		}
		return content{kind: "chat", text: joinNonEmpty("\n", lines...),
			quotedID: pm.GetContextInfo().GetStanzaID()}
	case m.GetEventMessage() != nil:
		em := m.GetEventMessage()
		return content{kind: "chat",
			text:     joinNonEmpty("\n", em.GetName(), em.GetDescription(), em.GetJoinLink()),
			quotedID: em.GetContextInfo().GetStanzaID()}
	case m.GetGroupInviteMessage() != nil:
		gm := m.GetGroupInviteMessage()
		return content{kind: "chat",
			text:     joinNonEmpty(", ", joinNonEmpty(" ", "Group invite:", gm.GetGroupName()), gm.GetCaption()),
			quotedID: gm.GetContextInfo().GetStanzaID()}
	case m.GetProtocolMessage() != nil:
		pm := m.GetProtocolMessage()
		switch pm.GetType() {
		case waE2E.ProtocolMessage_REVOKE:
			// A delete-for-everyone. Send an empty tombstone addressed to the deleted
			// message: It blanks that row and classify.py hides it. Keyed at the
			// revoke's own id, the deleted message stayed visible forever.
			target := pm.GetKey().GetID()
			if target == "" {
				return content{}
			}
			return content{kind: "revoked", editOf: target,
				targetFromMe: pm.GetKey().GetFromMe()}
		case waE2E.ProtocolMessage_MESSAGE_EDIT:
			// The edit carries the replacement message. Classify THAT and re-address it
			// to the original's key. Without this the archive kept the pre-edit text
			// forever on the live path (only the next phone backup corrected it).
			target := pm.GetKey().GetID()
			if target == "" || pm.GetEditedMessage() == nil {
				return content{}
			}
			c := classify(pm.GetEditedMessage())
			if c.kind == "" || c.editOf != "" { // no content, or a nested edit: Skip
				return content{}
			}
			c.editOf = target
			return c
		}
	}
	return content{}
}

// secretEdit turns a decrypted secretEncryptedMessage into the plain edit that
// classify reads. Seen in groups since 2026-11-17: WhatsApp encrypts edits
// them with the original message's secret, and the payload is the new content.
func secretEdit(enc *waE2E.SecretEncryptedMessage, plain *waE2E.Message) *waE2E.Message {
	if plain.GetProtocolMessage().GetType() == waE2E.ProtocolMessage_MESSAGE_EDIT {
		return plain
	}
	return &waE2E.Message{ProtocolMessage: &waE2E.ProtocolMessage{
		Type:          waE2E.ProtocolMessage_MESSAGE_EDIT.Enum(),
		Key:           enc.GetTargetMessageKey(),
		EditedMessage: plain,
	}}
}

// videoOf returns the message's video, or its round video note (ptvMessage),
// which has the same payload type.
func videoOf(m *waE2E.Message) *waE2E.VideoMessage {
	if v := m.GetVideoMessage(); v != nil {
		return v
	}
	return m.GetPtvMessage()
}

// pollCreation returns whichever poll-creation version the message carries. The
// field was re-versioned five times, all with the same payload type except V4,
// which wraps a whole inner message. Missing a version drops the poll silently.
func pollCreation(m *waE2E.Message) *waE2E.PollCreationMessage {
	for _, p := range []*waE2E.PollCreationMessage{
		m.GetPollCreationMessage(), m.GetPollCreationMessageV2(),
		m.GetPollCreationMessageV3(), m.GetPollCreationMessageV5(),
		m.GetPollCreationMessageV6(),
	} {
		if p != nil {
			return p
		}
	}
	if fp := m.GetPollCreationMessageV4(); fp != nil {
		return pollCreation(fp.GetMessage())
	}
	return nil
}

// locationText renders a pinned location as the most specific thing it carries:
// its name/address when WhatsApp resolved one, else the raw coordinates.
func locationText(lm *waE2E.LocationMessage) string {
	if s := joinNonEmpty(": ", lm.GetName(), lm.GetAddress()); s != "" {
		return s
	}
	return fmt.Sprintf("Location: %.6f, %.6f",
		lm.GetDegreesLatitude(), lm.GetDegreesLongitude())
}

// joinNonEmpty joins the parts that aren't empty, so a missing field never leaves
// a dangling separator.
func joinNonEmpty(sep string, parts ...string) string {
	kept := make([]string, 0, len(parts))
	for _, p := range parts {
		if p = strings.TrimSpace(p); p != "" {
			kept = append(kept, p)
		}
	}
	return strings.Join(kept, sep)
}

// buildOutMsg assembles the ingest OutMsg from already-extracted primitives, so
// the parity logic (media flag, type int, sender rule, text-vs-caption routing)
// is testable without proto/JID plumbing. `senderName` is the group sender's
// display name ("" for 1:1 or from-me, where the UI shows the chat title / "You").
func buildOutMsg(keyID string, fromMe, isGroup bool, senderName, senderJID string, tsUnix int64, c content) (OutMsg, bool) {
	// An edit or revoke is addressed to the message it replaces, not to its own
	// stanza id: the server dedups on (chat_id, from_me, key_id), so keying it at
	// the target makes the upsert rewrite that row in place. Its `ts` column is
	// not in the upsert's SET list, so the message keeps its original position.
	isRevoked := c.kind == "revoked"
	if c.editOf != "" {
		keyID = c.editOf
		if isRevoked {
			fromMe = c.targetFromMe
		}
	}
	if keyID == "" || c.kind == "" {
		return OutMsg{}, false
	}
	isMedia := mediaKinds[c.kind]

	out := OutMsg{
		KeyID:       keyID,
		FromMe:      fromMe,
		Timestamp:   tsUnix,
		MessageType: coalesceType(c.kind, isMedia),
		Meta:        isRevoked,
		Media:       isMedia,
		Sticker:     c.kind == "sticker",
	}
	// sender: Only groups carry a per-message sender name. For 1:1 or our own
	// messages it stays null (the app renders the chat title / "You").
	if !fromMe && isGroup && senderName != "" {
		s := senderName
		out.Sender = &s
	}
	// sender_jid: the full author JID, only meaningful for a group message we didn't
	// send (the participant to address a reply/reaction to). 1:1 / from-me derive it
	// at send time, so leave it null there.
	if !fromMe && isGroup && senderJID != "" {
		j := senderJID
		out.SenderJID = &j
	}
	// text lives in `data` for a text message; media carries `caption`. Revoked
	// messages have no content at all.
	if !isMedia && !isRevoked && c.text != "" {
		t := c.text
		out.Data = &t
	}
	if c.caption != "" {
		cap := c.caption
		out.Caption = &cap
	}
	if c.quotedID != "" {
		q := c.quotedID
		out.Reply = &q
	}
	if isMedia && c.mime != "" {
		m := c.mime
		out.Mime = &m
	}
	// Only the live path can supply this, and it is what lets a notification say
	// "Voice message (0:17)" instead of nothing at all.
	if isMedia && c.seconds > 0 {
		d := int(c.seconds)
		out.Duration = &d
	}
	return out, true
}

func coalesceType(kind string, isMedia bool) int {
	if v, ok := typeInt[kind]; ok {
		return v
	}
	if isMedia {
		return 1
	}
	return 0
}

// shapeMessage maps a live whatsmeow message event's parts into an OutMsg,
// returning false to skip (non-conversation chat, or nothing archivable).
func shapeMessage(info types.MessageInfo, msg *waE2E.Message) (chatID string, out OutMsg, ok bool) {
	chatID = normalizeChatID(info.Chat.ToNonAD().String())
	if skipChat(chatID) {
		return "", OutMsg{}, false
	}
	senderName := ""
	senderJID := ""
	if info.IsGroup && !info.IsFromMe {
		senderName = info.PushName
		senderJID = info.Sender.ToNonAD().String()
	}
	c := classify(unwrapUnknown(msg))
	if c.kind == "" {
		if fields := unknownFields(msg); len(fields) > 0 {
			logf("unsupported message %s in %s: fields %v", info.ID, chatID, fields)
			c = unsupported(fields)
		}
	}
	out, ok = buildOutMsg(info.ID, info.IsFromMe, info.IsGroup, senderName, senderJID, info.Timestamp.Unix(), c)
	if !ok {
		return "", OutMsg{}, false
	}
	return chatID, out, true
}

// shapeReaction extracts a live reaction from a message event, returning ok=false
// when the event isn't a reaction (or targets a skip chat / has no target id).
// whatsmeow delivers reactions as a Message with ReactionMessage set: classify()
// skips those, so they're archived only through this path.
func shapeReaction(info types.MessageInfo, msg *waE2E.Message) (ReactionOut, bool) {
	rm := msg.GetReactionMessage()
	if rm == nil {
		return ReactionOut{}, false
	}
	targetID := rm.GetKey().GetID()
	if targetID == "" {
		return ReactionOut{}, false
	}
	chatID := normalizeChatID(info.Chat.ToNonAD().String())
	if skipChat(chatID) {
		return ReactionOut{}, false
	}
	// Reaction timestamp is the sender's own clock when present; fall back to the
	// envelope time. Divide the ms field to our seconds convention.
	ts := info.Timestamp.Unix()
	if ms := rm.GetSenderTimestampMS(); ms != 0 {
		ts = ms / 1000
	}
	return ReactionOut{
		ChatID:         chatID,
		TargetStanzaID: targetID,
		Actor:          info.Sender.ToNonAD().String(),
		Emoji:          rm.GetText(),
		FromMe:         info.IsFromMe,
		Timestamp:      ts,
	}, true
}

// msgMapKey is the payload-unique outer key for a message inside a chat's
// messages map: `${from_me?1:0}:${key_id}`. The
// server dedups on the value's (key_id, from_me), so this only has to not collide.
func msgMapKey(o OutMsg) string {
	if o.FromMe {
		return "1:" + o.KeyID
	}
	return "0:" + o.KeyID
}

// noContentFields are the top-level Message fields that never hold something to
// show (keys, votes, pins, protocol messages). classify skips a message made of
// these alone, and anything else it skips gets a placeholder instead.
var noContentFields = map[protoreflect.Name]bool{
	"albumMessage": true, "encEventResponseMessage": true,
	"encReactionMessage": true,
	"keepInChatMessage":  true, "messageContextInfo": true,
	"pinInChatMessage": true, "pollUpdateMessage": true,
	"protocolMessage": true, "reactionMessage": true,
	"senderKeyDistributionMessage": true,
}

// unknownFields names the fields set on m that may carry content classify does
// not know. Feedback #27 (2026-11-16): A voice memo vanished without a trace.
func unknownFields(m *waE2E.Message) []string {
	var names []string
	m.ProtoReflect().Range(func(fd protoreflect.FieldDescriptor, _ protoreflect.Value) bool {
		if !noContentFields[fd.Name()] {
			names = append(names, string(fd.Name()))
		}
		return true
	})
	sort.Strings(names)
	return names
}

// mediaCopy describes a message that repeats the media of an earlier message, its
// parent. WhatsApp sends a photo in standard quality first and the HD copy as a
// second message. The clip of a live photo and a better video follow the same way.
type mediaCopy struct {
	parentID string
	// isImage: A better version of the parent's photo, not a clip or a video.
	isImage bool
}

// mediaCopyOf reads the link from a copy to its parent. It returns nil for every
// other message, album pictures included. Call it before unwrapUnknown, which
// drops the outer message. Feedback #41 (2026-12-24): Each copy showed as its own
// message.
func mediaCopyOf(m *waE2E.Message) *mediaCopy {
	inner := m
	if child := m.GetAssociatedChildMessage().GetMessage(); child != nil {
		inner = child
	}
	assoc := m.GetMessageContextInfo().GetMessageAssociation()
	if assoc == nil {
		assoc = inner.GetMessageContextInfo().GetMessageAssociation()
	}
	// History sync can lack the association. The paired type then still marks a copy.
	paired := inner.GetImageMessage().GetContextInfo().GetPairedMediaType()
	if v := videoOf(inner); v != nil {
		paired = v.GetContextInfo().GetPairedMediaType()
	}
	if !copyAssociations[assoc.GetAssociationType()] && !copyPairedTypes[paired] {
		return nil
	}
	return &mediaCopy{
		parentID: assoc.GetParentMessageKey().GetID(),
		isImage:  inner.GetImageMessage() != nil,
	}
}

var copyAssociations = map[waE2E.MessageAssociation_AssociationType]bool{
	waE2E.MessageAssociation_AV1_VIDEO_DUAL_UPLOAD:         true,
	waE2E.MessageAssociation_HD_IMAGE_DUAL_UPLOAD:          true,
	waE2E.MessageAssociation_HD_VIDEO_DUAL_UPLOAD:          true,
	waE2E.MessageAssociation_HEVC_VIDEO_DUAL_UPLOAD:        true,
	waE2E.MessageAssociation_MOTION_PHOTO:                  true,
	waE2E.MessageAssociation_ORIGINAL_IMAGE_DUAL_UPLOAD:    true,
	waE2E.MessageAssociation_ORIGINAL_VIDEO_DUAL_UPLOAD:    true,
	waE2E.MessageAssociation_STREAMED_HD_VIDEO_DUAL_UPLOAD: true,
}

var copyPairedTypes = map[waE2E.ContextInfo_PairedMediaType]bool{
	waE2E.ContextInfo_AV1_VIDEO_CHILD:      true,
	waE2E.ContextInfo_HD_IMAGE_CHILD:       true,
	waE2E.ContextInfo_HD_VIDEO_CHILD:       true,
	waE2E.ContextInfo_HEVC_VIDEO_CHILD:     true,
	waE2E.ContextInfo_MOTION_PHOTO_CHILD:   true,
	waE2E.ContextInfo_ORIGINAL_IMAGE_CHILD: true,
	waE2E.ContextInfo_ORIGINAL_VIDEO_CHILD: true,
	waE2E.ContextInfo_STREAMED_VIDEO_CHILD: true,
}

// unwrapUnknown returns the inner message of a wrapper whatsmeow does not unwrap
// (its sub-message has a `message` field), when classify knows that inner one.
// Otherwise it returns m.
func unwrapUnknown(m *waE2E.Message) *waE2E.Message {
	if classify(m).kind != "" {
		return m
	}
	r := m.ProtoReflect()
	for _, name := range unknownFields(m) {
		fd := r.Descriptor().Fields().ByName(protoreflect.Name(name))
		if fd.Kind() != protoreflect.MessageKind || fd.IsList() || fd.IsMap() {
			continue
		}
		sub := r.Get(fd).Message()
		inner := sub.Descriptor().Fields().ByName("message")
		if inner == nil || inner.Kind() != protoreflect.MessageKind || !sub.Has(inner) {
			continue
		}
		if im, ok := sub.Get(inner).Message().Interface().(*waE2E.Message); ok && classify(im).kind != "" {
			return im
		}
	}
	return m
}

// unsupported is the placeholder for a message classify cannot read, so the chat
// still shows that something arrived. The field names say what to add support for.
func unsupported(fields []string) content {
	return content{kind: "chat",
		text: "Unsupported message (" + strings.Join(fields, ", ") + "). Open WhatsApp to see it."}
}

// waitingContent is the placeholder for a message this device could not decrypt.
// whatsmeow asks the sender to resend, and the real message then overwrites it.
var waitingContent = content{kind: "chat", text: "Waiting for this message. Open WhatsApp to see it."}
