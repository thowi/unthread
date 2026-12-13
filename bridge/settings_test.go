package main

import (
	"encoding/json"
	"testing"
)

// The two conversions that are easy to get backwards: Millis -> seconds, and
// "forever" arriving as a negative end-timestamp rather than a flag.
func TestMutedUntilOf(t *testing.T) {
	cases := []struct {
		name  string
		muted bool
		endMS int64
		want  int64
	}{
		{"not muted", false, 0, 0},
		{"not muted, stale end kept out", false, 1788000000000, 0},
		{"forever (negative end)", true, -1, -1},
		{"forever (no end at all)", true, 0, -1},
		{"timed mute in millis", true, 1788000000000, 1788000000},
	}
	for _, c := range cases {
		if got := mutedUntilOf(c.muted, c.endMS); got != c.want {
			t.Errorf("%s: mutedUntilOf(%v, %d) = %d, want %d",
				c.name, c.muted, c.endMS, got, c.want)
		}
	}
}

// The envelope must serialize `settings` with the server's snake_case key, keep a
// zero (which is what CLEARS a mute), and omit the map entirely when empty.
func TestEnvelopeSettingsJSON(t *testing.T) {
	env := Envelope{
		Chats: map[string]ChatOut{},
		Settings: map[string]SettingsOut{
			"1@s.whatsapp.net": {MutedUntil: ptr(int64(-1))},
			"2@s.whatsapp.net": {MutedUntil: ptr(int64(0)), Pinned: ptr(false)},
		},
	}
	b, err := json.Marshal(env)
	if err != nil {
		t.Fatal(err)
	}
	var got struct {
		Settings map[string]map[string]any `json:"settings"`
	}
	if err := json.Unmarshal(b, &got); err != nil {
		t.Fatal(err)
	}
	if got.Settings["1@s.whatsapp.net"]["muted_until"] != float64(-1) {
		t.Errorf("muted forever = %v, want -1", got.Settings["1@s.whatsapp.net"]["muted_until"])
	}
	// omitempty on the FIELD must not drop a zero VALUE: An unmute is a 0, and
	// dropping it would leave the chat muted on our side forever.
	v, ok := got.Settings["2@s.whatsapp.net"]["muted_until"]
	if !ok || v != float64(0) {
		t.Errorf("unmute should serialize as 0, got %v (present=%v)", v, ok)
	}

	// An unpin is a false, and must go out for the same reason.
	if p, ok := got.Settings["2@s.whatsapp.net"]["pinned"]; !ok || p != false {
		t.Errorf("unpin should serialize as false, got %v (present=%v)", p, ok)
	}
	// A setting the event did not carry is absent, so the server leaves it be.
	if _, ok := got.Settings["1@s.whatsapp.net"]["pinned"]; ok {
		t.Errorf("a mute-only entry should not carry a pin: %s", b)
	}

	b2, _ := json.Marshal(Envelope{Chats: map[string]ChatOut{}})
	var got2 map[string]json.RawMessage
	_ = json.Unmarshal(b2, &got2)
	if _, ok := got2["settings"]; ok {
		t.Errorf("empty settings should be omitted, got %s", b2)
	}
}

// A mute and a pin for the same chat inside one flush window both go out: A live
// event carries one setting, and the later one must not erase the earlier.
func TestAddSettingsMergesFields(t *testing.T) {
	in := NewIngestor(&Config{})
	in.AddSettings("1@s.whatsapp.net", SettingsOut{MutedUntil: ptr(int64(-1))})
	in.AddSettings("1@s.whatsapp.net", SettingsOut{Pinned: ptr(true)})
	got := in.settings["1@s.whatsapp.net"]
	if got.MutedUntil == nil || *got.MutedUntil != -1 || got.Pinned == nil || !*got.Pinned {
		t.Errorf("merged settings = %+v, want muted -1 and pinned", got)
	}
}

func ptr[T any](v T) *T { return &v }
