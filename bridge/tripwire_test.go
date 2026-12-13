package main

import (
	"os"
	"path/filepath"
	"testing"

	"go.mau.fi/whatsmeow/store"
)

func marker(t *testing.T, body string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "unthread-bridge.tripped")
	if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestMarkerBlocks(t *testing.T) {
	now := store.GetWAVersion().String()
	cases := []struct {
		name, body string
		blocks     bool
	}{
		{"ban", "reason=TEMPORARY BAN: x\nversion=1.0.0\n", true},
		{"outdated, same build", "reason=" + outdatedPrefix + " x\nversion=" + now + "\n", true},
		{"outdated, new build", "reason=" + outdatedPrefix + " x\nversion=2.3000.1\n", false},
		{"outdated, before versions were recorded", "reason=" + outdatedPrefix + " x\n", false},
	}
	for _, c := range cases {
		path := marker(t, c.body)
		if got := markerBlocks(path); got != c.blocks {
			t.Errorf("%s: markerBlocks = %v, want %v", c.name, got, c.blocks)
		}
		if _, err := os.Stat(path); (err == nil) != c.blocks {
			t.Errorf("%s: marker kept = %v, want %v", c.name, err == nil, c.blocks)
		}
	}
	if markerBlocks(filepath.Join(t.TempDir(), "none")) {
		t.Error("no marker must not block")
	}
}
