package main

import (
	"encoding/json"
	"testing"
)

func TestUnreadSnapshot(t *testing.T) {
	cases := []struct {
		count      int
		marked     bool
		wantCount  int
		wantMarked bool
	}{
		{3, false, 3, false},  // real count from history sync
		{0, false, 0, false},  // read chat: Clears
		{0, true, 0, true},    // manually marked unread, no count
		{-1, false, 0, false}, // negative guarded to 0
		{5, true, 5, true},    // both (count wins for N, marked recorded)
	}
	for _, c := range cases {
		got := unreadSnapshot(c.count, c.marked)
		if got.UnreadCount != c.wantCount || got.MarkedUnread != c.wantMarked {
			t.Errorf("unreadSnapshot(%d,%v) = %+v, want {%d %v}",
				c.count, c.marked, got, c.wantCount, c.wantMarked)
		}
	}
}

func TestUnreadForRead(t *testing.T) {
	if got := unreadForRead(true); got != (UnreadOut{}) {
		t.Errorf("read=true should clear, got %+v", got)
	}
	// read=false is a manual mark-unread: Boolean only, no fabricated count.
	if got := unreadForRead(false); got.MarkedUnread != true || got.UnreadCount != 0 {
		t.Errorf("read=false = %+v, want {0 true}", got)
	}
}

// The envelope must serialize `unread` with the server's snake_case keys, and omit
// it entirely when empty (so an unread-free flush is byte-identical to before).
func TestEnvelopeUnreadJSON(t *testing.T) {
	env := Envelope{
		Chats:  map[string]ChatOut{},
		Unread: map[string]UnreadOut{"1@s.whatsapp.net": {UnreadCount: 2, MarkedUnread: false}},
	}
	b, err := json.Marshal(env)
	if err != nil {
		t.Fatal(err)
	}
	var got map[string]json.RawMessage
	if err := json.Unmarshal(b, &got); err != nil {
		t.Fatal(err)
	}
	u, ok := got["unread"]
	if !ok {
		t.Fatalf("envelope missing unread: %s", b)
	}
	var m map[string]map[string]any
	if err := json.Unmarshal(u, &m); err != nil {
		t.Fatal(err)
	}
	c := m["1@s.whatsapp.net"]
	if c["unread_count"] != float64(2) {
		t.Errorf("unread_count = %v, want 2", c["unread_count"])
	}
	if _, ok := c["marked_unread"]; !ok {
		t.Error("missing marked_unread key")
	}

	// Empty unread → key omitted.
	b2, _ := json.Marshal(Envelope{Chats: map[string]ChatOut{}})
	var got2 map[string]json.RawMessage
	_ = json.Unmarshal(b2, &got2)
	if _, ok := got2["unread"]; ok {
		t.Errorf("empty unread should be omitted, got %s", b2)
	}
}
