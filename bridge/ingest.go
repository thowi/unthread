package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"strings"
	"time"
)

// The three ingest endpoints, relative to cfg.BaseURL. Messages/contacts/unread/
// groups ride one envelope. Reactions and receipts each target an existing message
// by wire id, so they post separately.
const (
	waWebPath     = "/api/ingest/wa-web"
	reactionsPath = waWebPath + "/reactions"
	receiptsPath  = waWebPath + "/receipts"
)

// Ingestor batches shaped messages per chat and POSTs them to the VPS wa-web
// endpoint. Because the server dedups on
// (chat_id, from_me, key_id), re-sending an overlapping batch is harmless, so
// the buffer favors "send again on doubt" over "risk dropping".
type Ingestor struct {
	cfg    *Config
	client *http.Client

	// buffer, guarded by the single-goroutine run loop (no mutex: Add and flush
	// are only ever called from the same goroutine: See run()).
	chats    map[string]ChatOut
	contacts map[string]string // jid -> name, deduped
	nMsgs    int
	// WhatsApp-native unread snapshot, keyed by chat_id (last write wins before the
	// flush). Rides the same envelope as messages. See unread.go.
	unread map[string]UnreadOut
	// Live reactions, keyed by (chat|target|actor) so a rapid change/undo before a
	// flush collapses to the reactor's latest state (last write wins).
	reactions map[string]ReactionOut
	// Group metadata, keyed by chat_id (last write wins before the flush). See
	// group.go.
	groups map[string]GroupOut
	// WhatsApp's own per-chat settings (mute), keyed by chat_id (last write wins
	// before the flush). See settings.go.
	settings map[string]SettingsOut
	// Delivery/read receipts, keyed by (chat|target|actor|kind) so WhatsApp's
	// re-sends collapse to one row per thing that actually happened. See receipt.go.
	receipts map[string]ReceiptOut
	// A loaded spool file, deleted once a flush has sent everything (spool.go).
	spool string
}

func NewIngestor(cfg *Config) *Ingestor {
	return &Ingestor{
		cfg:       cfg,
		client:    &http.Client{Timeout: cfg.HTTPTimeout},
		chats:     map[string]ChatOut{},
		contacts:  map[string]string{},
		unread:    map[string]UnreadOut{},
		reactions: map[string]ReactionOut{},
		groups:    map[string]GroupOut{},
		settings:  map[string]SettingsOut{},
		receipts:  map[string]ReceiptOut{},
	}
}

// AddMessage buffers one shaped message under its chat, creating the chat entry
// on first sight. `name` is a best-effort chat display name (may be "").
func (in *Ingestor) AddMessage(chatID string, isGroup bool, name string, o OutMsg) {
	c, ok := in.chats[chatID]
	if !ok {
		typ := "individual"
		if isGroup {
			typ = "group"
		}
		c = ChatOut{Type: typ, Messages: map[string]OutMsg{}}
	}
	// A later, better name wins (e.g. group info resolved after the first message).
	if name != "" {
		n := name
		c.Name = &n
	}
	if _, dup := c.Messages[msgMapKey(o)]; !dup {
		in.nMsgs++
	}
	c.Messages[msgMapKey(o)] = o
	in.chats[chatID] = c
}

// AddContact buffers a jid->name mapping to ride along on the next flush.
func (in *Ingestor) AddContact(jid, name string) {
	name = strings.TrimSpace(name)
	if jid == "" || name == "" {
		return
	}
	in.contacts[jid] = name
}

// AddUnread buffers one chat's WhatsApp-native unread snapshot, overwriting any
// earlier buffered state for the same chat (last write wins before the flush).
func (in *Ingestor) AddUnread(chatID string, u UnreadOut) {
	if chatID == "" {
		return
	}
	in.unread[chatID] = u
}

// AddReaction buffers one live reaction, overwriting any earlier buffered state
// from the same reactor on the same target (last write wins before the flush).
func (in *Ingestor) AddReaction(r ReactionOut) {
	if r.TargetStanzaID == "" || r.Actor == "" {
		return
	}
	in.reactions[r.ChatID+"|"+r.TargetStanzaID+"|"+r.Actor] = r
}

// AddGroup buffers one chat's group metadata, overwriting any earlier buffered
// state for the same chat (last write wins before the flush).
func (in *Ingestor) AddGroup(chatID string, g GroupOut) {
	if chatID == "" {
		return
	}
	in.groups[chatID] = g
}

// AddSettings buffers one chat's WhatsApp-side settings, merged field by field
// into any earlier buffered state for the same chat (last write wins per field
// before the flush): A mute and a pin in the same window both go out.
func (in *Ingestor) AddSettings(chatID string, st SettingsOut) {
	if chatID == "" {
		return
	}
	cur := in.settings[chatID]
	if st.MutedUntil != nil {
		cur.MutedUntil = st.MutedUntil
	}
	if st.Pinned != nil {
		cur.Pinned = st.Pinned
	}
	in.settings[chatID] = cur
}

// AddReceipt buffers one delivery/read receipt. Keyed per (message, actor, kind),
// so a receipt WhatsApp re-sends before the flush is stored once.
func (in *Ingestor) AddReceipt(r ReceiptOut) {
	if r.TargetStanzaID == "" || r.Actor == "" || r.Kind == "" {
		return
	}
	in.receipts[r.ChatID+"|"+r.TargetStanzaID+"|"+r.Actor+"|"+r.Kind] = r
}

func (in *Ingestor) pending() int {
	return in.nMsgs + len(in.contacts) + len(in.unread) + len(in.reactions) +
		len(in.groups) + len(in.settings) + len(in.receipts)
}

// Flush POSTs whatever is buffered: messages/contacts to the wa-web envelope
// endpoint, live reactions to the reactions endpoint: Clearing each on its own
// success. A failed leg keeps its buffer (returns the error) so the next tick
// retries. The server dedups the overlap.
func (in *Ingestor) Flush(ctx context.Context) error {
	if in.nMsgs > 0 || len(in.contacts) > 0 || len(in.unread) > 0 ||
		len(in.groups) > 0 || len(in.settings) > 0 {
		if err := in.flushMessages(ctx); err != nil {
			return err
		}
	}
	if len(in.reactions) > 0 {
		if err := in.flushReactions(ctx); err != nil {
			return err
		}
	}
	if len(in.receipts) > 0 {
		if err := in.flushReceipts(ctx); err != nil {
			return err
		}
	}
	if in.spool != "" {
		if err := os.Remove(in.spool); err != nil && !errors.Is(err, os.ErrNotExist) {
			logf("could not remove spool %s: %v", in.spool, err)
		}
		in.spool = ""
	}
	return nil
}

// postJSON POSTs a body to one of the ingest endpoints under the shared Bearer
// auth, turning any non-2xx into an error labeled `what`. Shared by every flush
// leg so they can't drift on auth, timeout or error handling.
func (in *Ingestor) postJSON(ctx context.Context, path, what string, body any) error {
	raw, err := json.Marshal(body)
	if err != nil {
		return fmt.Errorf("marshal %s: %w", what, err)
	}
	url := strings.TrimRight(in.cfg.BaseURL, "/") + path
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, url, bytes.NewReader(raw))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+in.cfg.Token)

	resp, err := in.client.Do(req)
	if err != nil {
		return fmt.Errorf("POST %s: %w", url, err)
	}
	defer resp.Body.Close()
	respBody, _ := io.ReadAll(io.LimitReader(resp.Body, 4096))
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return fmt.Errorf("%s rejected: %s: %s", what, resp.Status,
			strings.TrimSpace(string(respBody)))
	}
	return nil
}

// flushMessages POSTs the buffered message/contact envelope. A 401/403 is
// returned as-is so the caller can log loudly (misconfigured token), but it is
// not treated as a tripwire event.
func (in *Ingestor) flushMessages(ctx context.Context) error {
	env := Envelope{Chats: in.chats}
	for jid, name := range in.contacts {
		env.Contacts = append(env.Contacts, ContactOut{JID: jid, Name: name})
	}
	if len(in.unread) > 0 {
		env.Unread = in.unread
	}
	if len(in.groups) > 0 {
		env.Groups = in.groups
	}
	if len(in.settings) > 0 {
		env.Settings = in.settings
	}

	if err := in.postJSON(ctx, waWebPath, "ingest", env); err != nil {
		return err
	}

	msgs, contacts, unread := in.nMsgs, len(in.contacts), len(in.unread)
	groups, settings := len(in.groups), len(in.settings)
	in.chats = map[string]ChatOut{}
	in.contacts = map[string]string{}
	in.unread = map[string]UnreadOut{}
	in.groups = map[string]GroupOut{}
	in.settings = map[string]SettingsOut{}
	in.nMsgs = 0
	logf("flushed %d messages, %d contacts, %d unread, %d groups, %d settings -> %s",
		msgs, contacts, unread, groups, settings, waWebPath)
	return nil
}

// flushReactions POSTs buffered live reactions to the reactions endpoint. Kept
// separate from the message envelope: Reactions target another message by wire id
// and the server upserts them (emoji change) or deletes them (emoji "" = removed).
func (in *Ingestor) flushReactions(ctx context.Context) error {
	list := make([]ReactionOut, 0, len(in.reactions))
	for _, r := range in.reactions {
		list = append(list, r)
	}
	if err := in.postJSON(ctx, reactionsPath, "reactions",
		map[string][]ReactionOut{"reactions": list}); err != nil {
		return err
	}
	n := len(in.reactions)
	in.reactions = map[string]ReactionOut{}
	logf("flushed %d reactions -> %s", n, reactionsPath)
	return nil
}

// flushReceipts POSTs buffered delivery/read receipts. Separate from the message
// envelope for the same reason reactions are: Each one targets an already-ingested
// message by wire id, and the server resolves + drops the ones it can't place.
func (in *Ingestor) flushReceipts(ctx context.Context) error {
	list := make([]ReceiptOut, 0, len(in.receipts))
	for _, r := range in.receipts {
		list = append(list, r)
	}
	if err := in.postJSON(ctx, receiptsPath, "receipts",
		map[string][]ReceiptOut{"receipts": list}); err != nil {
		return err
	}
	n := len(in.receipts)
	in.receipts = map[string]ReceiptOut{}
	logf("flushed %d receipts -> %s", n, receiptsPath)
	return nil
}

// pingServer does a cheap authenticated no-op POST (empty chats) to verify the
// base URL + token before we ever connect to WhatsApp, so a bad config fails at
// startup, not silently after buffering. The server accepts an empty envelope.
func (in *Ingestor) pingServer(ctx context.Context) error {
	ctx, cancel := context.WithTimeout(ctx, in.cfg.HTTPTimeout)
	defer cancel()
	url := strings.TrimRight(in.cfg.BaseURL, "/") + waWebPath
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, url,
		strings.NewReader(`{"chats":{}}`))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+in.cfg.Token)
	resp, err := in.client.Do(req)
	if err != nil {
		return fmt.Errorf("%w: %v", errUnreachable, err)
	}
	defer resp.Body.Close()
	io.Copy(io.Discard, io.LimitReader(resp.Body, 1<<16))
	if resp.StatusCode == http.StatusUnauthorized {
		return fmt.Errorf("token rejected (401): Check UNTHREAD_BRIDGE_TOKEN matches UNTHREAD_INGEST_TOKEN on the VPS")
	}
	if resp.StatusCode == http.StatusServiceUnavailable {
		return fmt.Errorf("server 503: UNTHREAD_INGEST_TOKEN not configured on the VPS")
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return fmt.Errorf("server preflight %s", resp.Status)
	}
	return nil
}

// The preflight never got an answer, as opposed to being answered with a no.
// Only this one is worth waiting out.
var errUnreachable = errors.New("server unreachable")

const (
	preflightWait  = 60 * time.Second
	preflightRetry = 2 * time.Second
)

// WaitForServer preflights, retrying while the server is simply not listening yet.
//
// A deploy restarts the backend and the bridge in the same instant. The bridge
// won that race by 11ms, exited 2, and systemd restarted it 15 seconds later,
// so every deploy cost a capture gap and left a failed unit in the log, which is
// exactly where a real failure would have hidden (2026-08-26).
//
// Only an unanswered call waits. A server that ANSWERS 401 or 503 is a
// misconfiguration, and failing fast on those is the whole point of having a
// preflight: It must never link a device and then silently drop everything.
func (in *Ingestor) WaitForServer(ctx context.Context) error {
	deadline := time.Now().Add(preflightWait)
	for first := true; ; first = false {
		err := in.pingServer(ctx)
		if err == nil || !errors.Is(err, errUnreachable) || !time.Now().Before(deadline) {
			return err
		}
		if first {
			logf("server not up yet (%v); retrying for %s", err, preflightWait)
		}
		select {
		case <-time.After(preflightRetry):
		case <-ctx.Done():
			return ctx.Err()
		}
	}
}
