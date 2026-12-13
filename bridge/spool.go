package main

// The spool: What the bridge could not hand to the server before it stopped.
// WhatsApp counts a message as delivered once the bridge has it and never sends
// it again, and there is no other source (the phone backup is retired). On
// 2026-11-18 a deploy stopped the server, then the bridge, and a message that
// arrived in those seconds was lost from memory. Now a failed final flush
// writes the buffer here, the next start loads it, and the first full flush
// deletes the file. A hard kill (SIGKILL) still loses the buffer.

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
)

// spoolFile is the buffer on disk. Fields mirror Ingestor's.
type spoolFile struct {
	Chats     map[string]ChatOut     `json:"chats"`
	Contacts  map[string]string      `json:"contacts"`
	Unread    map[string]UnreadOut   `json:"unread"`
	Reactions map[string]ReactionOut `json:"reactions"`
	Groups    map[string]GroupOut    `json:"groups"`
	Settings  map[string]SettingsOut `json:"settings"`
	Receipts  map[string]ReceiptOut  `json:"receipts"`
}

// SaveSpool writes what is still buffered, if anything.
func (in *Ingestor) SaveSpool(path string) error {
	if in.pending() == 0 {
		return nil
	}
	raw, err := json.Marshal(spoolFile{in.chats, in.contacts, in.unread,
		in.reactions, in.groups, in.settings, in.receipts})
	if err != nil {
		return err
	}
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, raw, 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}

// finalFlush is the last flush before exit: What it can't send goes to disk.
func (in *Ingestor) finalFlush(ctx context.Context, spool string) {
	err := in.Flush(ctx)
	if err == nil {
		return
	}
	logf("final flush failed: %v", err)
	if err := in.SaveSpool(spool); err != nil {
		logf("WARNING: could not save spool %s, buffer lost: %v", spool, err)
		return
	}
	logf("saved %d buffered items to %s for the next start", in.pending(), spool)
}

// LoadSpool puts a saved buffer back, on an empty Ingestor at startup. The file
// stays until a flush has sent everything (see Flush).
func (in *Ingestor) LoadSpool(path string) error {
	raw, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	var s spoolFile
	if err := json.Unmarshal(raw, &s); err != nil {
		return fmt.Errorf("spool %s: %w", path, err)
	}
	for id, c := range s.Chats {
		in.chats[id] = c
		in.nMsgs += len(c.Messages)
	}
	merge(in.contacts, s.Contacts)
	merge(in.unread, s.Unread)
	merge(in.reactions, s.Reactions)
	merge(in.groups, s.Groups)
	merge(in.settings, s.Settings)
	merge(in.receipts, s.Receipts)
	in.spool = path
	logf("loaded spool %s: %d messages, %d buffered in all", path, in.nMsgs, in.pending())
	return nil
}

func merge[V any](dst, src map[string]V) {
	for k, v := range src {
		dst[k] = v
	}
}
