package main

// Media download path: For the LIVE media messages the bridge forwards, fetch the
// decrypted bytes from WhatsApp and PUT them to the server's capped media cache
// (PUT /api/ingest/wa-web/media). This is what makes recent image/voice notes
// appear in the app without waiting for the next phone backup.
//
// Scope is deliberately narrow, so the feature can never flood or stall capture:
//   - LIVE only. History-sync media is NOT downloaded (a reconnect would otherwise
//     try to pull a whole backlog at once). It stays on the phone-backfill path,
//     exactly where it is today.
//   - Size-capped (UNTHREAD_BRIDGE_MEDIA_MAX_BYTES, 10 MiB). The cap, not the kind, is
//     what bounds this: Video and documents are covered too, so a clip posted
//     today has a preview instead of waiting for the next phone backup.
//   - Best-effort. Every failure just leaves the message's placeholder for a later
//     phone backfill to supersede, so media is never a reason to lose a message.

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"strings"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waE2E"
)

// mediaJob is one attachment to fetch and upload, tagged with the same
// (chatID, fromMe, keyID) identity the message envelope carries so the server
// attaches the bytes to the row the message flush created.
type mediaJob struct {
	chatID string
	fromMe bool
	keyID  string
	mime   string
	size   uint64
	// replace: Overwrite bytes the server already has (an HD copy of a photo).
	replace bool
	dl      whatsmeow.DownloadableMessage
}

// downloadableMedia returns the downloadable sub-message for every kind the
// server caches (image, sticker, audio/voice note, video, document), plus its
// mime and declared byte length. It returns nil for anything with no attachment,
// so only real media is ever queued.
func downloadableMedia(m *waE2E.Message) (dl whatsmeow.DownloadableMessage, mime string, size uint64) {
	switch {
	case m.GetImageMessage() != nil:
		im := m.GetImageMessage()
		return im, im.GetMimetype(), im.GetFileLength()
	case m.GetStickerMessage() != nil:
		sm := m.GetStickerMessage()
		return sm, sm.GetMimetype(), sm.GetFileLength()
	case m.GetAudioMessage() != nil:
		am := m.GetAudioMessage()
		return am, am.GetMimetype(), am.GetFileLength()
	case videoOf(m) != nil:
		vm := videoOf(m)
		return vm, vm.GetMimetype(), vm.GetFileLength()
	case m.GetDocumentMessage() != nil:
		dm := m.GetDocumentMessage()
		return dm, dm.GetMimetype(), dm.GetFileLength()
	}
	return nil, "", 0
}

// enqueueMedia queues a live media message for download+upload, if it is a
// server-previewable kind. Non-blocking: A full queue is dropped (the phone
// backfill still covers that message) so a media backlog never stalls capture.
func enqueueMedia(mediaCh chan<- mediaJob, chatID string, out OutMsg, msg *waE2E.Message, replace bool) {
	dl, mime, size := downloadableMedia(msg)
	if dl == nil {
		return
	}
	job := mediaJob{chatID: chatID, fromMe: out.FromMe, keyID: out.KeyID, mime: mime, size: size, replace: replace, dl: dl}
	select {
	case mediaCh <- job:
	default:
		logf("media queue full, skipping %s (phone backfill will cover it)", out.KeyID)
	}
}

// mediaWorker owns the download+upload path on its own goroutine, off the capture
// loop (Download is blocking network I/O). Serial by design: Live media volume is
// low, and serializing bounds the traffic added to WhatsApp's media servers.
type mediaWorker struct {
	cfg *Config
	// download is client.Download, a field so tests can fail it on purpose.
	download func(context.Context, whatsmeow.DownloadableMessage) ([]byte, error)
	http     *http.Client
	jobs     <-chan mediaJob
}

func newMediaWorker(cfg *Config, client *whatsmeow.Client, jobs <-chan mediaJob) *mediaWorker {
	return &mediaWorker{
		cfg:      cfg,
		download: client.Download,
		http:     &http.Client{Timeout: cfg.HTTPTimeout},
		jobs:     jobs,
	}
}

func (w *mediaWorker) loop(ctx context.Context) {
	for {
		select {
		case <-ctx.Done():
			return
		case j := <-w.jobs:
			w.handle(ctx, j)
		}
	}
}

func (w *mediaWorker) handle(ctx context.Context, j mediaJob) {
	// Pre-filter by declared size. The server also caps (413), but skipping here
	// avoids downloading a blob we'd only have rejected.
	if w.cfg.MediaMaxBytes > 0 && j.size > uint64(w.cfg.MediaMaxBytes) {
		return
	}
	data, ok := w.fetch(ctx, j)
	if !ok {
		return
	}
	w.upload(ctx, j, data)
}

// retryableDownload: Can another attempt at the same media succeed? A network
// error (DNS, reset, our own timeout) or a 5xx/429 is a passing moment. Any
// other HTTP status means the media expired or is gone, and a hash or length
// error means the bytes are wrong: Neither heals.
func retryableDownload(err error) bool {
	var httpErr whatsmeow.DownloadHTTPError
	if errors.As(err, &httpErr) {
		return httpErr.Response != nil && (httpErr.StatusCode >= 500 ||
			httpErr.StatusCode == http.StatusTooManyRequests)
	}
	var netErr net.Error
	return errors.As(err, &netErr)
}

// fetch downloads the media, sitting out a network outage with the same backoff
// and window as upload. whatsmeow retries a few times inside one attempt, but
// all within our per-attempt timeout: A 30-second DNS outage on 2026-11-01 used
// that up and lost an image for good.
func (w *mediaWorker) fetch(ctx context.Context, j mediaJob) ([]byte, bool) {
	started := time.Now()
	wait := w.cfg.FlushInterval
	for tries := 1; ; tries++ {
		dctx, cancel := context.WithTimeout(ctx, w.cfg.HTTPTimeout)
		data, err := w.download(dctx, j.dl)
		cancel()
		if err == nil {
			if tries > 1 {
				logf("media download for %s ok after %s (%d tries)", j.keyID,
					time.Since(started).Round(time.Second), tries)
			}
			return data, true
		}
		if !retryableDownload(err) || ctx.Err() != nil {
			logf("media download failed for %s: %v", j.keyID, err)
			return nil, false
		}
		if time.Since(started) >= w.cfg.MediaRetryWindow {
			logf("media download for %s gave up after %s (%d tries): %v",
				j.keyID, time.Since(started).Round(time.Second), tries, err)
			return nil, false
		}
		select {
		case <-time.After(wait):
		case <-ctx.Done():
			return nil, false
		}
		if wait *= 2; wait > mediaBackoffCap {
			wait = mediaBackoffCap
		}
	}
}

// mediaBackoffCap bounds the wait between download or upload attempts, so
// sitting out a long outage costs a handful of requests, not one per flush
// interval.
const mediaBackoffCap = 60 * time.Second

// retryableUpload: Is this response worth another attempt with the same bytes?
// 404 means the message envelope has not been ingested YET, not that it never
// will be. 0 is no response at all (the backend restarting mid-deploy), and
// 502/503 is the same thing seen through the reverse proxy. Everything else
// (413 too large, 401, 400) is terminal for these bytes.
func retryableUpload(status int) bool {
	return status == 0 || status == http.StatusNotFound ||
		status == http.StatusBadGateway || status == http.StatusServiceUnavailable
}

// upload PUTs the decrypted bytes, waiting out a late message envelope.
//
// The envelope and the bytes travel separately and the server can only attach
// bytes to a row that exists, so a PUT that overtakes the envelope gets a 404.
// That is a race, not a failure: The envelope flush retries forever, so the row
// always lands in the end. The only question is how late.
//
// It can be very late. A pipeline run holds the DB lock and rejects every flush
// with `409 pipeline busy` for as long as it runs (~8 minutes at the worst
// observed). This used to give up after 3 tries over ~15 seconds and then drop
// the decrypted bytes on the floor, which lost the attachment for good: Only the
// next phone backup could recover it. It cost ~8% of incoming images, every day.
//
// Still serial, and a burst behind a waiting job is fine: The lock frees for
// every buffered envelope at once, so the job after the head succeeds on its
// first PUT.
func (w *mediaWorker) upload(ctx context.Context, j mediaJob, data []byte) {
	started := time.Now()
	wait := w.cfg.FlushInterval
	for tries := 1; ; tries++ {
		status, err := w.put(ctx, j, data)
		if err == nil {
			// Quiet on the common first-try success: This line is here to make a
			// recovered attachment visible in `ut bridge-logs`.
			if tries > 1 {
				logf("media upload for %s ok after %s (%d tries)", j.keyID,
					time.Since(started).Round(time.Second), tries)
			}
			return
		}
		if !retryableUpload(status) {
			logf("media upload for %s failed (%d): %v", j.keyID, status, err)
			return
		}
		if time.Since(started) >= w.cfg.MediaRetryWindow {
			logf("media upload for %s gave up after %s (%d tries), last (%d): %v",
				j.keyID, time.Since(started).Round(time.Second), tries, status, err)
			return
		}
		select {
		case <-time.After(wait):
		case <-ctx.Done():
			return
		}
		if wait *= 2; wait > mediaBackoffCap {
			wait = mediaBackoffCap
		}
	}
}

// put streams the decrypted bytes to the server's media endpoint, tagged with the
// message identity in X-Wa-* headers (chat_id already normalized upstream).
func (w *mediaWorker) put(ctx context.Context, j mediaJob, data []byte) (int, error) {
	return putMedia(ctx, w.http, w.cfg, j.chatID, j.fromMe, j.keyID, j.mime, j.replace, data)
}

// putMedia is the raw PUT, shared with the send path: An image WE sent has to
// land in our own archive too, and it arrives as plaintext bytes we already hold
// rather than as something to download (send.go). Same endpoint, same identity
// headers, so a picture sent from the app is cached exactly like one received.
func putMedia(ctx context.Context, hc *http.Client, cfg *Config, chatID string,
	fromMe bool, keyID, mime string, replace bool, data []byte) (int, error) {
	url := strings.TrimRight(cfg.BaseURL, "/") + "/api/ingest/wa-web/media"
	req, err := http.NewRequestWithContext(ctx, http.MethodPut, url, bytes.NewReader(data))
	if err != nil {
		return 0, err
	}
	req.Header.Set("Content-Type", "application/octet-stream")
	req.Header.Set("Authorization", "Bearer "+cfg.Token)
	req.Header.Set("X-Wa-Chat-Id", chatID)
	req.Header.Set("X-Wa-From-Me", boolStr(fromMe))
	req.Header.Set("X-Wa-Key-Id", keyID)
	req.Header.Set("X-Wa-Mime", mime)
	req.Header.Set("X-Wa-Replace", boolStr(replace))

	resp, err := hc.Do(req)
	if err != nil {
		return 0, err
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(io.LimitReader(resp.Body, 4096))
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return resp.StatusCode, fmt.Errorf("%s: %s", resp.Status, strings.TrimSpace(string(body)))
	}
	return resp.StatusCode, nil
}

func boolStr(b bool) string {
	if b {
		return "1"
	}
	return "0"
}
