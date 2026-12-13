package main

// Delivery/read receipt capture: What WhatsApp draws as the grey ✓✓ / blue ✓✓
// on a message I sent.
//
// WhatsApp mirrors receipts for my messages to every device I have linked, so the
// bridge sees them for messages sent from the phone too, not only ones composed in
// unthread. Like unread capture this is CAPTURE-only (no live-account mutation),
// so it rides the same envelope auth and needs no ALLOW_ gate.
//
// It is strictly LIVE. A receipt is pushed once, when it happens. Nothing replays
// the delivery history of an older message, and the phone backup carries no
// per-recipient receipt data we can reach. So this fills in from the moment the
// bridge runs and never backfills, which is exactly why the server treats a
// message with no receipt rows as "unknown" and draws no ticks, rather than
// claiming it was never delivered (see db/schema.sql message_receipts).

import "go.mau.fi/whatsmeow/types"

// ReceiptOut is one recipient's receipt on one of my messages, as posted to
// /api/ingest/wa-web/receipts. Targets the message by its full wire id, the same
// way a reaction does: key_id would be ambiguous, the iOS export truncates it.
type ReceiptOut struct {
	ChatID         string `json:"chat_id"`
	TargetStanzaID string `json:"target_stanza_id"`
	Actor          string `json:"actor"` // recipient's JID (LID resolved to their PN)
	Kind           string `json:"kind"`  // delivered | read | played
	Timestamp      int64  `json:"ts"`
}

// receiptKind maps a whatsmeow receipt type to the kind we store, reporting
// ok=false for the ones that say nothing about a recipient having got or seen the
// message: my own devices acking a send ("sender"), my own reads from another
// device (read-self/played-self: Handled as an unread clear, not a receipt), and
// the transport-level ones (retry, server-error, inactive, peer_msg, hist_sync).
func receiptKind(t types.ReceiptType) (string, bool) {
	switch t {
	case types.ReceiptTypeDelivered: // the empty type, delivered to their device
		return "delivered", true
	case types.ReceiptTypeRead:
		return "read", true
	case types.ReceiptTypePlayed: // voice note / view-once opened. Implies read
		return "played", true
	}
	return "", false
}

// shapeReceipts fans one receipt event out to one row per message it covers.
// WhatsApp batches: Opening a chat acks every unread message in it at once, so a
// single read receipt commonly carries a dozen ids. Kept pure (no whatsmeow
// client) so the fan-out is unit-tested: See receipt_test.go.
func shapeReceipts(chatID, actor, kind string, ts int64, ids []types.MessageID) []ReceiptOut {
	if chatID == "" || actor == "" || kind == "" {
		return nil
	}
	out := make([]ReceiptOut, 0, len(ids))
	for _, id := range ids {
		if id == "" {
			continue
		}
		out = append(out, ReceiptOut{
			ChatID:         chatID,
			TargetStanzaID: string(id),
			Actor:          actor,
			Kind:           kind,
			Timestamp:      ts,
		})
	}
	return out
}
