package main

// Outbound send: the other half of the bridge's job. The web app queues messages/
// reactions the user composed in unthread (POST /api/chats/{id}/send). This polls
// that queue (GET /api/ingest/wa-web/send/pending), sends each via whatsmeow, and
// acks the outcome (POST .../send/ack). See docs/wa-send.md.
//
// SAFETY: Gated behind cfg.AllowSend (default off), when off we never poll and
// never send, so the feature ships completely dark until a supervised live-fire.
// Idempotency: Each action is sent with a DETERMINISTIC WhatsApp message id derived
// from its action_id, so a poll retry (ack lost / crash) re-delivers the same id and
// WhatsApp dedups it: No double-send.

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"image"
	_ "image/gif"  // registers the decoders image.DecodeConfig needs to read an
	_ "image/jpeg" // image's dimensions. WebP has none in the standard library,
	_ "image/png"  // so a WebP send simply goes without Width/Height.
	"io"
	"net/http"
	neturl "net/url"
	"strings"
	"time"

	"go.mau.fi/whatsmeow"
	waE2E "go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"google.golang.org/protobuf/proto"
)

// sendAction mirrors one row of the server's /send/pending payload.
type sendAction struct {
	ActionID          string  `json:"action_id"`
	ChatID            string  `json:"chat_id"`
	Kind              string  `json:"kind"` // "text" | "reply" | "react" | "edit"
	Body              string  `json:"body"`
	TargetStanzaID    *string `json:"target_stanza_id"`
	TargetParticipant *string `json:"target_participant"`
	TargetFromMe      *int    `json:"target_from_me"`
	TargetBody        *string `json:"target_body"`
	// Full JIDs of the people Body @-mentions, resolved server-side. The digits
	// stay in Body (that is what a client renders as a name); these are what
	// actually ping the person, via ContextInfo.MentionedJID.
	Mentions []string `json:"mentions"`
	// "image" only. The bytes are fetched separately (fetchMedia); only the small
	// preview JPEG rides in the payload, because WhatsApp wants it inside the
	// message itself and it is a few KB.
	MediaMime    string `json:"media_mime"`
	ThumbnailB64 string `json:"thumbnail_b64"`
}

type sendAck struct {
	ActionID string `json:"action_id"`
	Result   string `json:"result"` // "sent" | "error"
	Detail   string `json:"detail,omitempty"`
}

// Sender polls the outbound queue and sends via the shared whatsmeow client.
// msgCh/reactCh feed a successful send back into the SAME capture buffer inbound
// events use, so a message/reaction the user composed in unthread lands in our
// own DB too: Whatsmeow does NOT echo a device's own send back to that device
// (see reingest).
type Sender struct {
	cfg     *Config
	client  *whatsmeow.Client
	http    *http.Client
	msgCh   chan<- bufMsg
	reactCh chan<- ReactionOut
}

func NewSender(cfg *Config, client *whatsmeow.Client,
	msgCh chan<- bufMsg, reactCh chan<- ReactionOut) *Sender {
	return &Sender{cfg: cfg, client: client, msgCh: msgCh, reactCh: reactCh,
		http: &http.Client{Timeout: cfg.HTTPTimeout}}
}

// loop polls the send queue on a ticker until ctx is cancelled. Runs on its own
// goroutine (not the ingest loop) since a send does blocking network I/O. A no-op
// that never touches the network when sending is disabled.
func (s *Sender) loop(ctx context.Context) {
	if !s.cfg.AllowSend {
		logf("send: DISABLED (UNTHREAD_BRIDGE_ALLOW_SEND=0), not polling the send queue")
		return
	}
	logf("send: ENABLED, polling every %s", s.cfg.SendPollSeconds)
	t := time.NewTicker(s.cfg.SendPollSeconds)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			s.pollOnce(ctx)
		}
	}
}

// derivedMsgID maps an action_id to a stable WhatsApp message id (32 uppercase hex
// chars: WhatsApp's own id shape). Deterministic ⇒ resends are idempotent.
func derivedMsgID(actionID string) types.MessageID {
	sum := sha256.Sum256([]byte("ut-send:" + actionID))
	return types.MessageID(strings.ToUpper(hex.EncodeToString(sum[:16]))) // 32 hex chars
}

// resolveParticipant picks the ContextInfo participant (the quoted message's author)
// for a reply/reaction. Order: Our own JID for a message WE sent. The recovered
// author JID when present (groups). The chat itself for a 1:1. Else error.
func resolveParticipant(chatJID types.JID, a sendAction, ownJID types.JID) (types.JID, error) {
	if a.TargetFromMe != nil && *a.TargetFromMe == 1 {
		return ownJID.ToNonAD(), nil
	}
	if a.TargetParticipant != nil && *a.TargetParticipant != "" {
		return types.ParseJID(*a.TargetParticipant)
	}
	if chatJID.Server == types.DefaultUserServer { // 1:1 → the other party is the chat
		return chatJID, nil
	}
	return types.EmptyJID, fmt.Errorf("no participant for group target (missing sender_jid)")
}

// buildMessage turns one action into the whatsmeow message to send. Reactions go
// through client.BuildReaction. text/reply are plain proto. An image is the one
// kind with network of its own (it fetches its bytes and uploads them) so it
// also returns that plaintext, which the caller feeds back into our own archive
// (a send is never echoed to the sending device, so nothing else would).
func (s *Sender) buildMessage(ctx context.Context, a sendAction,
	chatJID types.JID) (*waE2E.Message, []byte, error) {
	switch a.Kind {
	case "text":
		// A plain Conversation carries no ContextInfo, so a message with
		// mentions has to go as an ExtendedTextMessage. Same text either way.
		if ci := mentionContext(a); ci != nil {
			return &waE2E.Message{ExtendedTextMessage: &waE2E.ExtendedTextMessage{
				Text: proto.String(a.Body), ContextInfo: ci}}, nil, nil
		}
		return &waE2E.Message{Conversation: proto.String(a.Body)}, nil, nil

	case "reply":
		if a.TargetStanzaID == nil || *a.TargetStanzaID == "" {
			return nil, nil, fmt.Errorf("reply without target stanza id")
		}
		ci, err := s.quoteContext(a, chatJID)
		if err != nil {
			return nil, nil, err
		}
		return &waE2E.Message{ExtendedTextMessage: &waE2E.ExtendedTextMessage{
			Text: proto.String(a.Body), ContextInfo: ci}}, nil, nil

	case "image":
		msg, raw, err := s.buildImage(ctx, a, chatJID)
		return msg, raw, err

	case "react":
		if a.TargetStanzaID == nil || *a.TargetStanzaID == "" {
			return nil, nil, fmt.Errorf("react without target stanza id")
		}
		part, err := resolveParticipant(chatJID, a, *s.client.Store.ID)
		if err != nil {
			return nil, nil, err
		}
		return s.client.BuildReaction(chatJID, part,
			types.MessageID(*a.TargetStanzaID), a.Body), nil, nil

	case "edit":
		// No participant to resolve: An edit is always addressed to a message of
		// OUR own (the server refuses any other), and BuildEdit fills the key
		// from that. The server also checks WhatsApp's 15-minute window, so what
		// arrives here is already inside it.
		if a.TargetStanzaID == nil || *a.TargetStanzaID == "" {
			return nil, nil, fmt.Errorf("edit without target stanza id")
		}
		edited := &waE2E.Message{Conversation: proto.String(a.Body)}
		if ci := mentionContext(a); ci != nil {
			edited = &waE2E.Message{ExtendedTextMessage: &waE2E.ExtendedTextMessage{
				Text: proto.String(a.Body), ContextInfo: ci}}
		}
		return s.client.BuildEdit(chatJID, types.MessageID(*a.TargetStanzaID),
			edited), nil, nil

	default:
		return nil, nil, fmt.Errorf("unknown kind %q", a.Kind)
	}
}

// mentionContext is the ContextInfo a message needs for its @-mentions alone,
// or nil when it has none. The quote path builds its own and fills the same
// field in (see quoteContext): A reply can mention people too.
func mentionContext(a sendAction) *waE2E.ContextInfo {
	if len(a.Mentions) == 0 {
		return nil
	}
	return &waE2E.ContextInfo{MentionedJID: a.Mentions}
}

// quoteContext builds the ContextInfo that makes a message a reply. Shared by
// the text reply and the image reply: The same three fields either way.
func (s *Sender) quoteContext(a sendAction, chatJID types.JID) (*waE2E.ContextInfo, error) {
	part, err := resolveParticipant(chatJID, a, *s.client.Store.ID)
	if err != nil {
		return nil, err
	}
	ci := &waE2E.ContextInfo{
		StanzaID:    proto.String(*a.TargetStanzaID),
		Participant: proto.String(part.String()),
	}
	if a.TargetBody != nil && *a.TargetBody != "" {
		ci.QuotedMessage = &waE2E.Message{Conversation: proto.String(*a.TargetBody)}
	} else {
		ci.QuotedMessage = &waE2E.Message{Conversation: proto.String("")}
	}
	ci.MentionedJID = a.Mentions
	return ci, nil
}

// buildImage fetches the queued bytes, uploads them to WhatsApp, and wraps the
// result in an ImageMessage. Returns the plaintext alongside so the caller can
// put it in our own media cache after the send.
//
// The upload happens HERE, per attempt, rather than once at queue time: An upload
// is only good for this send, and a retry after a failed one has to redo it
// anyway. Width/Height are best-effort: Go decodes JPEG/PNG/GIF but not WebP, and
// a missing size only costs the recipient a layout hint.
func (s *Sender) buildImage(ctx context.Context, a sendAction,
	chatJID types.JID) (*waE2E.Message, []byte, error) {
	raw, err := s.fetchMedia(ctx, a.ActionID)
	if err != nil {
		return nil, nil, fmt.Errorf("fetch image bytes: %w", err)
	}
	up, err := s.client.Upload(ctx, raw, whatsmeow.MediaImage)
	if err != nil {
		return nil, nil, fmt.Errorf("upload image: %w", err)
	}
	im := &waE2E.ImageMessage{
		URL:           proto.String(up.URL),
		DirectPath:    proto.String(up.DirectPath),
		MediaKey:      up.MediaKey,
		Mimetype:      proto.String(a.MediaMime),
		FileEncSHA256: up.FileEncSHA256,
		FileSHA256:    up.FileSHA256,
		FileLength:    proto.Uint64(up.FileLength),
	}
	if a.Body != "" {
		im.Caption = proto.String(a.Body)
	}
	if cfg, _, err := image.DecodeConfig(bytes.NewReader(raw)); err == nil {
		im.Width = proto.Uint32(uint32(cfg.Width))
		im.Height = proto.Uint32(uint32(cfg.Height))
	}
	if thumb, err := base64.StdEncoding.DecodeString(a.ThumbnailB64); err == nil && len(thumb) > 0 {
		im.JPEGThumbnail = thumb
	}
	if a.TargetStanzaID != nil && *a.TargetStanzaID != "" {
		ci, err := s.quoteContext(a, chatJID)
		if err != nil {
			return nil, nil, err
		}
		im.ContextInfo = ci
	} else {
		// No quote, so the caption's mentions are the only thing a ContextInfo
		// would carry. Nil when there are none, which leaves the field unset.
		im.ContextInfo = mentionContext(a)
	}
	return &waE2E.Message{ImageMessage: im}, raw, nil
}

// fetchMedia pulls one queued image's bytes from the server. They are not in the
// pending payload on purpose: The bridge re-polls that every few seconds, and a
// multi-MB blob would be re-serialized and re-sent every time.
func (s *Sender) fetchMedia(ctx context.Context, actionID string) ([]byte, error) {
	url := strings.TrimRight(s.cfg.BaseURL, "/") +
		"/api/ingest/wa-web/send/media/" + neturl.PathEscape(actionID)
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Authorization", "Bearer "+s.cfg.Token)
	resp, err := s.http.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		body, _ := io.ReadAll(io.LimitReader(resp.Body, 4096))
		return nil, fmt.Errorf("%s: %s", resp.Status, strings.TrimSpace(string(body)))
	}
	// Bounded by the same cap the media path uses, so a wrong URL can never make
	// the bridge hold an unbounded blob.
	return io.ReadAll(io.LimitReader(resp.Body, int64(s.cfg.MediaMaxBytes)+1))
}

// sendOne sends a single action and returns its ack.
func (s *Sender) sendOne(ctx context.Context, a sendAction) sendAck {
	chatJID, err := types.ParseJID(a.ChatID)
	if err != nil {
		return sendAck{a.ActionID, "error", "bad chat jid: " + err.Error()}
	}
	msg, raw, err := s.buildMessage(ctx, a, chatJID)
	if err != nil {
		return sendAck{a.ActionID, "error", err.Error()}
	}
	resp, err := s.client.SendMessage(ctx, chatJID, msg,
		whatsmeow.SendRequestExtra{ID: derivedMsgID(a.ActionID)})
	if err != nil {
		return sendAck{a.ActionID, "error", err.Error()}
	}
	s.reingest(ctx, a, chatJID, resp)
	if raw != nil {
		s.putSentMedia(ctx, a, chatJID, resp, raw)
	}
	return sendAck{a.ActionID, "sent", string(resp.ID)}
}

// reingest feeds a just-sent action back into the capture buffer. whatsmeow does
// NOT echo a device's own send back to itself, so without this the message/
// reaction the user composed in unthread reaches WhatsApp but never lands in our
// own DB: It shows as an optimistic bubble, then vanishes on the next refetch (a
// reaction never appears at all). We synthesize the SAME shape the inbound-capture
// path (shape.go) produces for an own message/reaction, keyed by the server-
// assigned id + timestamp so it dedups against the phone-backup copy later. Runs
// only on a confirmed send, and every write is idempotent (message dedups on
// (chat_id,from_me,key_id), reaction upserts on (msg_id,actor)), so an ack-retry
// resend re-ingests harmlessly.
func (s *Sender) reingest(ctx context.Context, a sendAction, chatJID types.JID,
	resp whatsmeow.SendResponse) {
	ts := resp.Timestamp.Unix()
	if ts <= 0 {
		ts = time.Now().Unix()
	}
	chatID := normalizeChatID(chatJID.ToNonAD().String())
	isGroup := chatJID.Server == types.GroupServer

	if a.Kind == "react" {
		// Empty emoji = reaction removed → server deletes. Mirrors shapeReaction.
		send(ctx, s.reactCh, ReactionOut{
			ChatID:         chatID,
			TargetStanzaID: derefStr(a.TargetStanzaID),
			Actor:          s.client.Store.ID.ToNonAD().String(),
			Emoji:          a.Body,
			Timestamp:      ts,
		})
		return
	}

	// text / reply / edit → a from-me chat message. A reply carries its quoted
	// target so the app renders the quote, matching a phone-captured reply. An
	// edit is addressed to the message it replaces (editOf), exactly as an
	// INBOUND edit is (shape.go): buildOutMsg keys it at the target so the
	// server's upsert rewrites that row's text where it stands, instead of
	// appending the new text as a second message.
	c := content{kind: "chat", text: a.Body}
	switch a.Kind {
	case "reply":
		c.quotedID = derefStr(a.TargetStanzaID)
	case "edit":
		c.editOf = derefStr(a.TargetStanzaID)
	case "image":
		// Same shape an INBOUND image gets (shape.go classify), so the row is
		// media with a caption rather than a chat message whose text happens to
		// be the caption. putSentMedia then attaches the bytes to it.
		c = content{kind: "image", caption: a.Body, mime: a.MediaMime,
			quotedID: derefStr(a.TargetStanzaID)}
	}
	out, ok := buildOutMsg(string(resp.ID), true, isGroup, "", "", ts, c)
	if !ok {
		return
	}
	// We watched this one go out, which is what received_ts records for a live
	// capture. It is also what tells the server this message is receipt-era, so a
	// send that nobody has acked yet reads as "sent" instead of "unknown".
	out.ReceivedTimestamp = &ts
	send(ctx, s.msgCh, bufMsg{chatID: chatID, isGroup: isGroup, msg: out})
}

// putSentMedia files the picture we just sent into our own media cache. The
// inbound path downloads bytes from WhatsApp for this. Here we already hold the
// plaintext, so it is the same PUT with the download skipped.
//
// Best-effort, and deliberately after the ack-worthy work: The send has already
// succeeded by this point, and failing to cache a preview must never turn a
// delivered message into a retry that delivers it twice. Retried on 404 the same
// way the inbound path is: The envelope has to be flushed before the server has
// a row to hang the bytes on.
func (s *Sender) putSentMedia(ctx context.Context, a sendAction, chatJID types.JID,
	resp whatsmeow.SendResponse, raw []byte) {
	chatID := normalizeChatID(chatJID.ToNonAD().String())
	for attempt := 0; attempt < 3; attempt++ {
		status, err := putMedia(ctx, s.http, s.cfg, chatID, true, string(resp.ID),
			a.MediaMime, false, raw)
		if err == nil {
			return
		}
		if status == http.StatusNotFound {
			select {
			case <-time.After(s.cfg.FlushInterval):
				continue
			case <-ctx.Done():
				return
			}
		}
		logf("send: caching sent image %s failed (%d): %v", a.ActionID, status, err)
		return
	}
	logf("send: caching sent image %s gave up: message not ingested after retries",
		a.ActionID)
}

func derefStr(s *string) string {
	if s == nil {
		return ""
	}
	return *s
}

// pollOnce fetches pending actions, sends each, and acks. A no-op (and no network
// call) when sending is disabled or the client isn't connected.
func (s *Sender) pollOnce(ctx context.Context) {
	if !s.cfg.AllowSend || s.client == nil || s.client.Store.ID == nil {
		return
	}
	actions, err := s.fetchPending(ctx, s.client.IsConnected() && s.client.IsLoggedIn())
	if err != nil {
		logf("send: fetch pending failed: %v", err)
		return
	}
	if len(actions) == 0 {
		return
	}
	acks := make([]sendAck, 0, len(actions))
	for _, a := range actions {
		ack := s.sendOne(ctx, a)
		if ack.Result == "sent" {
			logf("send: %s %s -> %s (id %s)", a.Kind, a.ActionID, a.ChatID, ack.Detail)
		} else {
			logf("send: %s %s FAILED: %s", a.Kind, a.ActionID, ack.Detail)
		}
		acks = append(acks, ack)
	}
	if err := s.postAcks(ctx, acks); err != nil {
		logf("send: post acks failed (will retry next poll): %v", err)
	}
}

// fetchPending doubles as the bridge's heartbeat: The server shows the app as
// offline when these polls stop, or report `connected=0` for too long. While
// disconnected it returns no actions, so a send is not burned on a dead socket.
func (s *Sender) fetchPending(ctx context.Context, connected bool) ([]sendAction, error) {
	flag := "0"
	if connected {
		flag = "1"
	}
	url := strings.TrimRight(s.cfg.BaseURL, "/") + "/api/ingest/wa-web/send/pending?connected=" + flag
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Authorization", "Bearer "+s.cfg.Token)
	resp, err := s.http.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, fmt.Errorf("pending %s: %s", resp.Status, strings.TrimSpace(string(body)))
	}
	var out struct {
		Actions []sendAction `json:"actions"`
	}
	if err := json.Unmarshal(body, &out); err != nil {
		return nil, err
	}
	return out.Actions, nil
}

func (s *Sender) postAcks(ctx context.Context, acks []sendAck) error {
	body, err := json.Marshal(map[string][]sendAck{"acks": acks})
	if err != nil {
		return err
	}
	url := strings.TrimRight(s.cfg.BaseURL, "/") + "/api/ingest/wa-web/send/ack"
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, url, bytes.NewReader(body))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+s.cfg.Token)
	resp, err := s.http.Do(req)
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
