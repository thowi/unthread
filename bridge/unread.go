package main

// WhatsApp-native unread capture. This is what lets the app show the green unread
// badges + "Unread" filter without the Chrome extension. It is CAPTURE-only (no
// live-account mutation), so unlike the send/read-write paths it needs no ALLOW_
// gate: It rides the same envelope as message capture.
//
// Two honest sources, never a reconstructed guess (a count rebuilt from incoming
// messages would drift, so we don't):
//   - History sync: The Conversation carries an accurate UnreadCount + a
//     MarkedAsUnread flag. That's a real number, so we forward it as-is.
//   - Live events.MarkChatAsRead: WhatsApp signals only a read/unread BOOLEAN (no
//     count). A read clears the chat; a not-read is a manual "mark as unread", which
//     has no number anyway, so we report marked_unread with count 0, and the server
//     flags one message. Incoming messages themselves never touch unread here.
//
// Server contract (api/ingest.py _apply_wa_unread): N = count if count>0 else
// (1 if marked). So an accurate count flags the last N incoming. A bare mark flags 1.

// unreadSnapshot is the accurate history-sync snapshot (count is a real number).
func unreadSnapshot(count int, marked bool) UnreadOut {
	if count < 0 {
		count = 0
	}
	return UnreadOut{UnreadCount: count, MarkedUnread: marked}
}

// unreadForRead maps a live read-state boolean (events.MarkChatAsRead): Read =>
// cleared. Not read => manually marked unread (no count, so count 0 + marked).
func unreadForRead(read bool) UnreadOut {
	if read {
		return UnreadOut{}
	}
	return UnreadOut{MarkedUnread: true}
}
