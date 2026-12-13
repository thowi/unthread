package main

import (
	"testing"

	"go.mau.fi/whatsmeow/proto/waE2E"
	"google.golang.org/protobuf/proto"
)

// downloadableMedia must pick up every attachment kind the server caches (image,
// sticker, audio/voice, video, document) and nothing else. What bounds this path
// is the size cap, not the kind.
func TestDownloadableMedia(t *testing.T) {
	img := &waE2E.Message{ImageMessage: &waE2E.ImageMessage{
		Mimetype: proto.String("image/jpeg"), FileLength: proto.Uint64(2048)}}
	if dl, mime, size := downloadableMedia(img); dl == nil || mime != "image/jpeg" || size != 2048 {
		t.Errorf("image: got (%v,%q,%d), want non-nil image/jpeg 2048", dl, mime, size)
	}

	sticker := &waE2E.Message{StickerMessage: &waE2E.StickerMessage{
		Mimetype: proto.String("image/webp"), FileLength: proto.Uint64(500)}}
	if dl, mime, _ := downloadableMedia(sticker); dl == nil || mime != "image/webp" {
		t.Errorf("sticker: got (%v,%q), want non-nil image/webp", dl, mime)
	}

	audio := &waE2E.Message{AudioMessage: &waE2E.AudioMessage{
		Mimetype: proto.String("audio/ogg"), FileLength: proto.Uint64(9000)}}
	if dl, mime, size := downloadableMedia(audio); dl == nil || mime != "audio/ogg" || size != 9000 {
		t.Errorf("audio: got (%v,%q,%d), want non-nil audio/ogg 9000", dl, mime, size)
	}

	video := &waE2E.Message{VideoMessage: &waE2E.VideoMessage{
		Mimetype: proto.String("video/mp4"), FileLength: proto.Uint64(1 << 20)}}
	if dl, mime, size := downloadableMedia(video); dl == nil || mime != "video/mp4" || size != 1<<20 {
		t.Errorf("video: got (%v,%q,%d), want non-nil video/mp4 1MiB", dl, mime, size)
	}
	doc := &waE2E.Message{DocumentMessage: &waE2E.DocumentMessage{
		Mimetype: proto.String("application/pdf"), FileLength: proto.Uint64(4096)}}
	if dl, mime, size := downloadableMedia(doc); dl == nil || mime != "application/pdf" || size != 4096 {
		t.Errorf("document: got (%v,%q,%d), want non-nil application/pdf 4096", dl, mime, size)
	}

	// No attachment → never queued.
	text := &waE2E.Message{Conversation: proto.String("hi")}
	if dl, _, _ := downloadableMedia(text); dl != nil {
		t.Error("text should be skipped")
	}
}

func TestBoolStr(t *testing.T) {
	if boolStr(true) != "1" || boolStr(false) != "0" {
		t.Errorf("boolStr = %q/%q, want 1/0", boolStr(true), boolStr(false))
	}
}
