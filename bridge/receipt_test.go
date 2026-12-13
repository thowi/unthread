package main

import (
	"testing"

	"go.mau.fi/whatsmeow/types"
)

// Only the three receipt types that say a RECIPIENT got or saw the message may
// become rows. The rest are about me (my own devices acking, my own reads from
// another device) or about the transport, and storing them would turn my own
// activity into someone else's read.
func TestReceiptKind(t *testing.T) {
	want := map[types.ReceiptType]string{
		types.ReceiptTypeDelivered: "delivered",
		types.ReceiptTypeRead:      "read",
		types.ReceiptTypePlayed:    "played",
	}
	for rt, kind := range want {
		got, ok := receiptKind(rt)
		if !ok || got != kind {
			t.Errorf("receiptKind(%q) = %q,%v; want %q,true", rt, got, ok, kind)
		}
	}
	for _, rt := range []types.ReceiptType{
		types.ReceiptTypeSender, types.ReceiptTypeReadSelf, types.ReceiptTypePlayedSelf,
		types.ReceiptTypeRetry, types.ReceiptTypeServerError, types.ReceiptTypeInactive,
		types.ReceiptTypePeerMsg, types.ReceiptTypeHistorySync,
	} {
		if got, ok := receiptKind(rt); ok {
			t.Errorf("receiptKind(%q) = %q,true; want not-ok", rt, got)
		}
	}
}

// One receipt commonly covers many messages: Opening a chat acks everything
// unread in it at once. Each id has to become its own row, since each is a
// separate message whose ticks change.
func TestShapeReceiptsFansOutPerMessage(t *testing.T) {
	got := shapeReceipts("c@g.us", "41@s.whatsapp.net", "read", 1700,
		[]types.MessageID{"A", "B", "C"})
	if len(got) != 3 {
		t.Fatalf("got %d rows, want 3: %+v", len(got), got)
	}
	for i, id := range []string{"A", "B", "C"} {
		if got[i].TargetStanzaID != id {
			t.Errorf("row %d targets %q, want %q", i, got[i].TargetStanzaID, id)
		}
		if got[i].Kind != "read" || got[i].Actor != "41@s.whatsapp.net" ||
			got[i].ChatID != "c@g.us" || got[i].Timestamp != 1700 {
			t.Errorf("row %d = %+v", i, got[i])
		}
	}
}

// A row we can't attribute is worse than no row: it would either fail to match a
// message or, for an empty actor, count as an anonymous extra reader in a group.
func TestShapeReceiptsDropsUnattributable(t *testing.T) {
	ids := []types.MessageID{"A"}
	if got := shapeReceipts("", "41@s.whatsapp.net", "read", 1, ids); got != nil {
		t.Errorf("no chat should yield nothing, got %+v", got)
	}
	if got := shapeReceipts("c@g.us", "", "read", 1, ids); got != nil {
		t.Errorf("no actor should yield nothing, got %+v", got)
	}
	if got := shapeReceipts("c@g.us", "41@s.whatsapp.net", "", 1, ids); got != nil {
		t.Errorf("no kind should yield nothing, got %+v", got)
	}
	got := shapeReceipts("c@g.us", "41@s.whatsapp.net", "read", 1,
		[]types.MessageID{"A", "", "B"})
	if len(got) != 2 {
		t.Errorf("empty message id should be skipped, got %+v", got)
	}
}

// WhatsApp re-sends receipts freely. Within one flush the buffer must collapse
// them per (message, actor, kind), but a SECOND kind from the same person is a
// real state change (delivered, then read) and must survive.
func TestAddReceiptDedupsPerKind(t *testing.T) {
	in := NewIngestor(&Config{})
	r := ReceiptOut{ChatID: "c@g.us", TargetStanzaID: "A", Actor: "41@s", Kind: "delivered", Timestamp: 1}
	in.AddReceipt(r)
	in.AddReceipt(r)
	if len(in.receipts) != 1 {
		t.Fatalf("duplicate receipt buffered twice: %+v", in.receipts)
	}
	r.Kind = "read"
	in.AddReceipt(r)
	if len(in.receipts) != 2 {
		t.Errorf("delivered+read from one actor should both buffer: %+v", in.receipts)
	}
	// Nothing addressable → nothing buffered.
	in.AddReceipt(ReceiptOut{ChatID: "c@g.us", Kind: "read"})
	if len(in.receipts) != 2 {
		t.Errorf("receipt with no target/actor was buffered: %+v", in.receipts)
	}
}
