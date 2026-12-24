// Command unthread-bridge is the unthread protocol-client sidecar: A headless
// WhatsApp multi-device companion (via whatsmeow) that captures incoming and
// outgoing messages and pushes them to the VPS ingest endpoint
// (POST /api/ingest/wa-web). It exists to archive WhatsApp history WITHOUT
// keeping a browser tab open.
//
// It is CAPTURE-FIRST: Capture always runs. The two write-back paths are each
// gated OFF by default and dark until deliberately enabled: Outbound send
// (send.go, UNTHREAD_BRIDGE_ALLOW_SEND) and read-state write-back (mark.go,
// UNTHREAD_BRIDGE_ALLOW_READ, mark our archive/snooze triage read/unread via app-state).
// Its one non-negotiable feature is the ban tripwire (tripwire.go): The instant
// WhatsApp signals enforcement, it halts and refuses to reconnect.
//
// Pairing (linking this as a device on the primary account) is a one-time
// interactive step done with `unthread-bridge -pair`; the systemd service never pairs
// unattended.
package main

import (
	"context"
	"flag"
	"fmt"
	"log"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"
	"time"

	"github.com/mdp/qrterminal/v3"
	qrcode "github.com/skip2/go-qrcode"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waCompanionReg"
	"go.mau.fi/whatsmeow/store"
	"go.mau.fi/whatsmeow/store/sqlstore"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	waLog "go.mau.fi/whatsmeow/util/log"
	"google.golang.org/protobuf/proto"

	_ "modernc.org/sqlite" // pure-Go SQLite driver, registered as "sqlite" (no CGO)
)

func logf(format string, args ...any) { log.Printf(format, args...) }

// setDeviceIdentity gives the linked device an honest, recognizable name.
// whatsmeow's default advertises Os="whatsmeow" / PlatformType=UNKNOWN, which
// WhatsApp renders as "Other device" (a "?" avatar) and puts the library's own
// name on the wire. We set a name we can pick out in the phone's linked-devices
// list. PlatformType=DESKTOP renders a clean single-line label instead of the
// "Google Chrome (macOS)" two-part form. This is cosmetic: The device string is
// not a ban signal (tulir/whatsmeow#469, Baileys ships a fake macOS-Chrome name
// by default and it's unremarkable), so we deliberately do NOT impersonate a real
// browser: a half-real disguise on a client that doesn't behave like WhatsApp Web
// is a worse tell than honesty. store.DeviceProps is a process-global consumed at
// link time, so set it once, before any client is created. It only takes effect
// on a fresh pairing. It does not rewrite an already-linked session.
func setDeviceIdentity() {
	store.DeviceProps.Os = proto.String("unthread")
	store.DeviceProps.PlatformType = waCompanionReg.DeviceProps_DESKTOP.Enum()
}

// bufMsg / bufContact are handed from the whatsmeow event goroutine to the
// single run-loop goroutine that owns the Ingestor buffer, so no lock is needed.
type bufMsg struct {
	chatID  string
	isGroup bool
	name    string
	msg     OutMsg
}
type bufContact struct{ jid, name string }
type bufUnread struct {
	chatID string
	u      UnreadOut
}

func main() {
	log.SetFlags(log.LstdFlags | log.LUTC)
	setDeviceIdentity() // before any pairing or client creation (both paths)
	pair := flag.Bool("pair", false, "interactively link this device by scanning a terminal QR; required on first run")
	flag.Parse()

	// Pairing is a self-contained, config-free step: It only links the device and
	// writes the session DB. It deliberately does NOT need the VPS URL/token (those
	// gate the capture loop, not device linking), so it can run anywhere.
	if *pair {
		if err := runPairing(); err != nil {
			logf("pairing failed: %v", err)
			os.Exit(1)
		}
		return
	}

	cfg, err := LoadConfig()
	if err != nil {
		logf("config error: %v", err)
		os.Exit(2)
	}

	// A previous run tripped the ban wire. Stay halted until a human clears it.
	if markerBlocks(cfg.TrippedFile) {
		logf("REFUSING TO START: ban tripwire marker present at %s. "+
			"Investigate, unlink the device on your phone if needed, then remove the file.", cfg.TrippedFile)
		os.Exit(tripExitCode)
	}

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	ing := NewIngestor(cfg)
	// Fail fast on a bad URL/token BEFORE touching WhatsApp, so a misconfig never
	// links a device and then silently drops everything. A server that is merely
	// still starting is waited out rather than treated as one: See WaitForServer.
	if err := ing.WaitForServer(ctx); err != nil {
		logf("server preflight failed: %v", err)
		os.Exit(2)
	}
	logf("server preflight ok: %s", cfg.BaseURL)
	if err := ing.LoadSpool(cfg.SpoolFile); err != nil {
		logf("WARNING: %v", err)
	}

	logLevel := env("UNTHREAD_BRIDGE_LOG_LEVEL", "INFO")
	dbLog := waLog.Stdout("db", logLevel, true)
	desynced := make(chan struct{}, 1)
	clientLog := desyncLogger{Logger: waLog.Stdout("client", logLevel, true), desynced: desynced}

	dsn := "file:" + cfg.SessionDB + "?_pragma=foreign_keys(1)&_pragma=busy_timeout(5000)"
	container, err := sqlstore.New(ctx, "sqlite", dsn, dbLog)
	if err != nil {
		logf("open session store %s: %v", cfg.SessionDB, err)
		os.Exit(2)
	}
	defer container.Close()

	device, err := container.GetFirstDevice(ctx)
	if err != nil {
		logf("load device: %v", err)
		os.Exit(2)
	}

	client := whatsmeow.NewClient(device, clientLog)
	// Capture-only footprint: don't broadcast presence/online status.
	client.EnableAutoReconnect = true // benign network blips reconnect. Bans do NOT (tripwire wins)

	// No session yet. With UNTHREAD_BRIDGE_WEB_ADDR set, serve the live pairing status (the
	// web app's /pair page renders it for a click-to-link UX) and block until a device
	// links, then fall through to capture. Without it, just point the user at -pair
	// rather than linking unattended.
	if client.Store.ID == nil {
		webAddr := os.Getenv("UNTHREAD_BRIDGE_WEB_ADDR")
		if webAddr == "" {
			logf("NOT LINKED. This bridge has no WhatsApp session yet.\n" +
				"  Link a device once (config-free):\n" +
				"    ./unthread-bridge -pair            # scan a QR in this terminal\n" +
				"  Or set UNTHREAD_BRIDGE_WEB_ADDR so this daemon serves the pairing status itself\n" +
				"  (the web app's /pair page renders it). Linking to your primary account is the\n" +
				"  one high-risk, hard-to-reverse step: Do it deliberately.")
			os.Exit(1)
		}
		logf("no session yet: Serving the pairing status at %s until a device links", webAddr)
		if err := serveStatus(ctx, client, webAddr, cfg.SessionDB); err != nil {
			logf("pairing failed: %v", err)
			os.Exit(1)
		}
		// Linked now (session persisted). Fall through to the capture path.
	}

	msgCh := make(chan bufMsg, 1024)
	contactCh := make(chan bufContact, 256)
	reactCh := make(chan ReactionOut, 256)
	unreadCh := make(chan bufUnread, 256)
	groupCh := make(chan bufGroup, 256)
	settingsCh := make(chan bufSettings, 256)
	// Receipts are the chattiest event we handle: Opening one busy chat acks every
	// message in it, one event per recipient in a group, so give them more room.
	receiptCh := make(chan ReceiptOut, 1024)

	// Media download runs on its own goroutine (blocking downloads, off the capture
	// loop). Nil channel when disabled, so handleMessage never enqueues. See media.go.
	var mediaCh chan mediaJob
	if cfg.AllowMedia {
		mediaCh = make(chan mediaJob, 256)
		go newMediaWorker(cfg, client, mediaCh).loop(ctx)
	}

	tripwire := NewTripwire(client, cfg.TrippedFile, func() {
		// best-effort final flush on trip (own short-lived context)
		fctx, cancel := context.WithTimeout(context.Background(), cfg.HTTPTimeout)
		defer cancel()
		ing.finalFlush(fctx, cfg.SpoolFile)
	})

	client.AddEventHandler(func(evt any) {
		// The tripwire always sees the event first and may os.Exit.
		tripwire.Handle(evt)
		switch e := evt.(type) {
		case *events.Message:
			if !openSecret(ctx, client, e) {
				break
			}
			resolveChatPN(ctx, client, &e.Info)
			handleMessage(ctx, msgCh, reactCh, mediaCh, e)
		case *events.UndecryptableMessage:
			resolveChatPN(ctx, client, &e.Info)
			handleUndecryptable(ctx, msgCh, e)
		case *events.HistorySync:
			if cfg.HistorySync {
				handleHistorySync(ctx, client, msgCh, unreadCh, e)
			}
		case *events.MarkChatAsRead:
			handleMarkRead(ctx, client, unreadCh, e)
		case *events.Receipt:
			handleReceipt(ctx, client, unreadCh, receiptCh, e)
		case *events.Connected:
			logf("connected to WhatsApp as %s", safeJID(client))
			go pushContacts(ctx, client, contactCh)
			go syncGroups(ctx, client, groupCh)
			go syncSettings(ctx, client, cfg.SessionDB, settingsCh)
		case *events.Mute:
			go handleMute(ctx, client, settingsCh, e)
		case *events.Pin:
			go handlePin(ctx, client, settingsCh, e)
		case *events.DeleteForMe:
			go handleDeleteForMe(ctx, client, msgCh, e)
		case *events.AppStateSyncComplete:
			handleAppStateSync(ctx, client, cfg.SessionDB, settingsCh, e)
		case *events.GroupInfo:
			go handleGroupInfo(ctx, client, groupCh, e)
		case *events.JoinedGroup:
			handleJoinedGroup(ctx, groupCh, e)
		case *events.Disconnected:
			logf("disconnected (whatsmeow will auto-reconnect unless the tripwire halted us)")
		}
	})

	if err := client.Connect(); err != nil {
		logf("connect failed: %v", err)
		os.Exit(1)
	}

	// Outbound send: Poll the queue on its own goroutine (blocking network I/O, so
	// kept off the ingest loop). Dark unless UNTHREAD_BRIDGE_ALLOW_SEND=1. Feeds a
	// confirmed send back into the same capture buffer (msgCh/reactCh) so our own
	// composed messages/reactions land in our DB. See docs/wa-send.md.
	go NewSender(cfg, client, msgCh, reactCh).loop(ctx)

	// Read-state write-back: Apply archive/snooze triage (mark read/unread) to the
	// live account via app-state. Own goroutine. Dark unless UNTHREAD_BRIDGE_ALLOW_READ=1.
	// See docs/wa-readstate-writeback.md.
	go NewMarker(cfg, client, desynced).loop(ctx)

	// Run loop owns the buffer: Serialize message/contact intake and periodic
	// flushes on one goroutine so the Ingestor needs no lock.
	runErr := run(ctx, cfg, ing, msgCh, contactCh, reactCh, unreadCh, groupCh,
		settingsCh, receiptCh)

	logf("shutting down: disconnecting")
	client.Disconnect()
	if runErr != nil {
		logf("run loop ended: %v", runErr)
	}
}

// run is the single owner of the ingest buffer. It drains shaped messages and
// contacts, flushes on a ticker or when the buffer is large, and does a final
// flush on shutdown.
func run(ctx context.Context, cfg *Config, ing *Ingestor, msgCh <-chan bufMsg, contactCh <-chan bufContact, reactCh <-chan ReactionOut, unreadCh <-chan bufUnread, groupCh <-chan bufGroup, settingsCh <-chan bufSettings, receiptCh <-chan ReceiptOut) error {
	ticker := time.NewTicker(cfg.FlushInterval)
	defer ticker.Stop()

	flush := func(reason string) {
		if err := ing.Flush(ctx); err != nil {
			logf("flush (%s) failed, will retry: %v", reason, err)
		}
	}

	for {
		select {
		case <-ctx.Done():
			logf("signal received; final flush")
			fctx, cancel := context.WithTimeout(context.Background(), cfg.HTTPTimeout)
			ing.finalFlush(fctx, cfg.SpoolFile)
			cancel()
			return nil
		case m := <-msgCh:
			ing.AddMessage(m.chatID, m.isGroup, m.name, m.msg)
			if ing.nMsgs >= cfg.FlushMaxMsgs {
				flush("buffer-full")
			}
		case c := <-contactCh:
			ing.AddContact(c.jid, c.name)
		case u := <-unreadCh:
			ing.AddUnread(u.chatID, u.u)
		case r := <-reactCh:
			ing.AddReaction(r)
		case g := <-groupCh:
			ing.AddGroup(g.chatID, g.g)
		case st := <-settingsCh:
			ing.AddSettings(st.chatID, st.s)
		case r := <-receiptCh:
			ing.AddReceipt(r)
		case <-ticker.C:
			flush("tick")
		}
	}
}

// resolveChatPN rewrites a 1:1 chat addressed by LID (@lid) to its phone-number
// JID (@s.whatsapp.net), so live messages land on the SAME chat as the phone-
// backup history instead of a duplicate @lid chat. WhatsApp addresses the same
// conversation by PN or LID depending on context. Without this, one contact
// splits into two chats (see docs/wa-send.md, the LID dedup note).
//
// whatsmeow learns the LID<->PN mapping from message metadata (SenderAlt /
// contact sync). If the mapping isn't known yet, we leave the LID untouched: No
// worse than today, and the next backup ingest still reconciles by stanza_id.
// Group chats (@g.us) are never rewritten (only the 1:1 chat identity is a LID).
func resolveChatPN(ctx context.Context, client *whatsmeow.Client, info *types.MessageInfo) {
	info.Chat = resolvePNForChat(ctx, client, info.Chat)
}

// resolvePNForChat maps a 1:1 chat JID addressed by LID (@lid) to its phone-number
// JID when whatsmeow knows the mapping, else returns it unchanged. Shared by the
// message path (resolveChatPN) and unread capture so both land on the same chat,
// and by receipt capture to give one recipient one identity (same LID->PN map).
func resolvePNForChat(ctx context.Context, client *whatsmeow.Client, chat types.JID) types.JID {
	if client == nil || client.Store == nil || chat.Server != types.HiddenUserServer {
		return chat
	}
	pn, err := client.Store.LIDs.GetPNForLID(ctx, chat)
	if err != nil || pn.IsEmpty() || pn.Server != types.DefaultUserServer {
		return chat
	}
	return pn
}

// handleMarkRead forwards a live read/unread change (made on another device) as a
// WhatsApp-native unread snapshot. The event carries only a boolean, so a mark-
// unread reports marked_unread with no count (see unread.go). LID chats resolve to
// their PN like messages, so unread lands on the same chat.
func handleMarkRead(ctx context.Context, client *whatsmeow.Client, unreadCh chan<- bufUnread, e *events.MarkChatAsRead) {
	if e.Action == nil {
		return
	}
	chatID := normalizeChatID(resolvePNForChat(ctx, client, e.JID).String())
	if skipChat(chatID) {
		return
	}
	send(ctx, unreadCh, bufUnread{chatID: chatID, u: unreadForRead(e.Action.GetRead())})
}

// handleReceipt splits events.Receipt down its two meanings, by who sent it.
//
// MINE (IsFromMe): I read the chat on another of my own devices → clear its
// WhatsApp-native unread. Not every read fires events.MarkChatAsRead: Reacting to
// a message (and some quick-read paths) clears the phone's badge via a read
// RECEIPT with no app-state mutation, so without this those chats stay
// stale-unread until the next reconnect. A "sender" receipt is just another of my
// devices acking my own send and means nothing here.
//
// THEIRS: Someone got or read a message I sent → a delivery/read receipt, the
// ✓✓ ticks (receipt.go). The server drops any that doesn't land on a from_me
// message, so a stray receipt can never mark someone else's message as read by me.
func handleReceipt(ctx context.Context, client *whatsmeow.Client, unreadCh chan<- bufUnread, receiptCh chan<- ReceiptOut, e *events.Receipt) {
	chatID := normalizeChatID(resolvePNForChat(ctx, client, e.MessageSource.Chat).String())
	if skipChat(chatID) {
		return
	}
	if e.Type == types.ReceiptTypeReadSelf ||
		(e.Type == types.ReceiptTypeRead && e.MessageSource.IsFromMe) {
		send(ctx, unreadCh, bufUnread{chatID: chatID, u: unreadForRead(true)})
		return
	}
	if e.MessageSource.IsFromMe {
		return
	}
	kind, ok := receiptKind(e.Type)
	if !ok {
		return
	}
	// Same LID->PN resolution as the chat id: A recipient who acks under a LID and
	// again under their phone number must count as one reader, not two.
	actor := resolvePNForChat(ctx, client, e.MessageSource.Sender.ToNonAD()).String()
	for _, r := range shapeReceipts(chatID, actor, kind, e.Timestamp.Unix(), e.MessageIDs) {
		send(ctx, receiptCh, r)
	}
}

// handleMessage shapes a live message and forwards it to the run loop. When media
// download is enabled (mediaCh != nil), a live image/voice message is also queued
// for byte download+upload, so its media appears without a phone backup.
func handleMessage(ctx context.Context, msgCh chan<- bufMsg, reactCh chan<- ReactionOut, mediaCh chan<- mediaJob, e *events.Message) {
	if e.Message == nil {
		return
	}
	// A reaction is a Message with ReactionMessage set. It carries no archivable
	// content, so route it to the reactions buffer and stop (shapeMessage would
	// skip it anyway).
	msg := unwrapUnknown(e.Message)
	dup := mediaCopyOf(e.Message)
	if dup != nil && (!dup.isImage || dup.parentID == "") {
		return // the parent already shows it
	}
	if r, ok := shapeReaction(e.Info, msg); ok {
		send(ctx, reactCh, r)
		return
	}
	chatID, out, ok := shapeMessage(e.Info, msg)
	if !ok {
		return
	}
	if dup != nil {
		// Better bytes for the parent's photo, no message of its own.
		out.KeyID = dup.parentID
		if mediaCh != nil {
			enqueueMedia(mediaCh, chatID, out, msg, true)
		}
		return
	}
	// Received-now: The live path is the only one that knows this. History sync
	// replays old messages, so it leaves received_ts null rather than claiming
	// they all arrived at reconnect time.
	now := time.Now().Unix()
	out.ReceivedTimestamp = &now
	send(ctx, msgCh, bufMsg{chatID: chatID, isGroup: e.Info.IsGroup, msg: out})
	if mediaCh != nil && out.Media {
		enqueueMedia(mediaCh, chatID, out, msg, false)
	}
}

// openSecret replaces a secretEncryptedMessage with the edit it holds. It runs
// before resolveChatPN, since whatsmeow looks the secret up by the original chat.
// It returns false when decryption fails: The edit is then lost, and a
// placeholder would only read as a new message (feedback 2026-11-26).
func openSecret(ctx context.Context, client *whatsmeow.Client, e *events.Message) bool {
	enc := e.Message.GetSecretEncryptedMessage()
	if enc == nil {
		return true
	}
	plain, err := client.DecryptSecretEncryptedMessage(ctx, e)
	if err != nil {
		logf("secret message %s (%s) in %s: %v", e.Info.ID, enc.GetSecretEncType(), e.Info.Chat, err)
		return false
	}
	logf("secret message %s (%s) in %s: opened", e.Info.ID, enc.GetSecretEncType(), e.Info.Chat)
	e.Message = secretEdit(enc, plain)
	return true
}

// handleUndecryptable stores a placeholder for a message this device could not
// decrypt. Without it the message was simply missing from the app. A later
// successful retry arrives as events.Message under the same id and overwrites it.
func handleUndecryptable(ctx context.Context, msgCh chan<- bufMsg, e *events.UndecryptableMessage) {
	if e.DecryptFailMode == events.DecryptFailHide {
		return
	}
	chatID := normalizeChatID(e.Info.Chat.ToNonAD().String())
	if skipChat(chatID) {
		return
	}
	logf("undecryptable message %s in %s (unavailable=%v)", e.Info.ID, chatID, e.IsUnavailable)
	senderName, senderJID := "", ""
	if e.Info.IsGroup && !e.Info.IsFromMe {
		senderName, senderJID = e.Info.PushName, e.Info.Sender.ToNonAD().String()
	}
	out, ok := buildOutMsg(e.Info.ID, e.Info.IsFromMe, e.Info.IsGroup, senderName, senderJID,
		e.Info.Timestamp.Unix(), waitingContent)
	if !ok {
		return
	}
	now := time.Now().Unix()
	out.ReceivedTimestamp = &now
	send(ctx, msgCh, bufMsg{chatID: chatID, isGroup: e.Info.IsGroup, msg: out})
}

// handleDeleteForMe hides a message deleted with "Delete for me" on another
// device. It ships the same tombstone a revoke does, addressed to that message.
func handleDeleteForMe(ctx context.Context, client *whatsmeow.Client, msgCh chan<- bufMsg, e *events.DeleteForMe) {
	chatID := normalizeChatID(resolvePNForChat(ctx, client, e.ChatJID).String())
	if skipChat(chatID) {
		return
	}
	isGroup := e.ChatJID.Server == types.GroupServer
	out, ok := buildOutMsg(e.MessageID, e.IsFromMe, isGroup, "", "", e.Timestamp.Unix(), content{kind: "revoked"})
	if !ok {
		return
	}
	send(ctx, msgCh, bufMsg{chatID: chatID, isGroup: isGroup, msg: out})
}

// handleHistorySync forwards the on-link backfill blob. Each stored message is a
// WebMessageInfo. ParseWebMessage turns it back into the same shape as a live
// event, so shapeMessage is reused verbatim. Conversation.Name gives the chat's
// display name for free during backfill.
func handleHistorySync(ctx context.Context, client *whatsmeow.Client, msgCh chan<- bufMsg, unreadCh chan<- bufUnread, e *events.HistorySync) {
	convs := e.Data.GetConversations()
	total := 0
	for _, conv := range convs {
		jid, err := types.ParseJID(conv.GetID())
		if err != nil {
			continue
		}
		name := conv.GetName()
		// WhatsApp-native unread rides along: History sync gives an accurate count.
		// Emit for every conversation (sets AND clears) so a now-read chat is cleared.
		if chatID := normalizeChatID(resolvePNForChat(ctx, client, jid).String()); !skipChat(chatID) {
			send(ctx, unreadCh, bufUnread{
				chatID: chatID,
				u:      unreadSnapshot(int(conv.GetUnreadCount()), conv.GetMarkedAsUnread()),
			})
		}
		for _, hmsg := range conv.GetMessages() {
			parsed, err := client.ParseWebMessage(jid, hmsg.GetMessage())
			if err != nil || parsed.Message == nil || !openSecret(ctx, client, parsed) ||
				mediaCopyOf(parsed.Message) != nil {
				continue
			}
			chatID, out, ok := shapeMessage(parsed.Info, parsed.Message)
			if !ok {
				continue
			}
			send(ctx, msgCh, bufMsg{chatID: chatID, isGroup: parsed.Info.IsGroup, name: name, msg: out})
			total++
		}
	}
	logf("history sync: forwarded %d messages across %d conversations", total, len(convs))
}

// pushContacts reads the linked device's contact list and forwards name mappings
// so the server can resolve senders/mentions. Runs off the event goroutine (it
// does a DB read).
func pushContacts(ctx context.Context, client *whatsmeow.Client, contactCh chan<- bufContact) {
	contacts, err := client.Store.Contacts.GetAllContacts(ctx)
	if err != nil {
		logf("contact sync: %v", err)
		return
	}
	n := 0
	for jid, info := range contacts {
		name := info.FullName
		if name == "" {
			name = info.PushName
		}
		if name == "" {
			name = info.BusinessName
		}
		if name == "" {
			continue
		}
		send(ctx, contactCh, bufContact{jid: jid.ToNonAD().String(), name: name})
		n++
	}
	logf("contact sync: forwarded %d named contacts", n)
}

// send delivers to a channel but respects shutdown, so the event goroutine never
// blocks forever on a full channel during a drain.
func send[T any](ctx context.Context, ch chan<- T, v T) {
	select {
	case ch <- v:
	case <-ctx.Done():
	}
}

func safeJID(client *whatsmeow.Client) string {
	if client.Store != nil && client.Store.ID != nil {
		return client.Store.ID.String()
	}
	return "(unknown)"
}

// runPairing runs the interactive QR link flow: The only step that touches the
// account's device list. It is config-free: it opens just the session store and
// links the device, writing the session DB on success. Each QR code is written
// both to the terminal (for interactive use) and to a PNG (for sharing), and the
// PNG is refreshed as WhatsApp rotates codes (~every 20s) until the phone scans.
func runPairing() error {
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	dataDir := env("UNTHREAD_BRIDGE_DATA_DIR", ".")
	sessionDB := env("UNTHREAD_BRIDGE_SESSION_DB", filepath.Join(dataDir, "unthread-bridge-session.db"))
	qrPath := env("UNTHREAD_BRIDGE_QR_PNG", filepath.Join(dataDir, "unthread-bridge-qr.png"))
	logLevel := env("UNTHREAD_BRIDGE_LOG_LEVEL", "INFO")

	container, err := sqlstore.New(ctx, "sqlite",
		"file:"+sessionDB+"?_pragma=foreign_keys(1)&_pragma=busy_timeout(5000)",
		waLog.Stdout("db", logLevel, true))
	if err != nil {
		return fmt.Errorf("open session store %s: %w", sessionDB, err)
	}
	defer container.Close()

	device, err := container.GetFirstDevice(ctx)
	if err != nil {
		return fmt.Errorf("load device: %w", err)
	}
	client := whatsmeow.NewClient(device, waLog.Stdout("client", logLevel, true))
	if client.Store.ID != nil {
		logf("already linked as %s, nothing to pair (session: %s)", client.Store.ID.String(), sessionDB)
		return nil
	}

	qrChan, err := client.GetQRChannel(ctx)
	if err != nil {
		return fmt.Errorf("get QR channel: %w", err)
	}
	if err := client.Connect(); err != nil {
		return fmt.Errorf("connect: %w", err)
	}
	defer client.Disconnect()

	for item := range qrChan {
		switch item.Event {
		case "code":
			if err := qrcode.WriteFile(item.Code, qrcode.Medium, 512, qrPath); err != nil {
				logf("WARNING: could not write QR PNG %s: %v", qrPath, err)
			} else {
				logf("QR_PNG_READY %s (valid ~%s: Scan promptly)", qrPath, item.Timeout)
			}
			fmt.Println("\nScan in WhatsApp: Settings -> Linked devices -> Link a device")
			qrterminal.GenerateHalfBlock(item.Code, qrterminal.L, os.Stdout)
		case "success":
			logf("PAIRED SUCCESSFULLY as %s. Session saved to %s", safeJID(client), sessionDB)
			_ = os.Remove(qrPath) // don't leave a stale QR image behind
			return nil
		case "timeout":
			return fmt.Errorf("pairing timed out before the QR was scanned: Rerun -pair")
		default:
			if item.Error != nil {
				return fmt.Errorf("pairing error: %w", item.Error)
			}
			logf("pairing: %s", item.Event)
		}
	}
	return nil
}
