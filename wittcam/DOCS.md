# Move a WittCam recorder to this app

Keep the old archive and a separate verified backup. Only one process should request images or settings from the HP10. Even a second viewer fetching a snapshot directly can interrupt a capture.

## Prepare Green

Install the app with `active` off. Set `host` to the reserved camera IP. Copy the home latitude, longitude, elevation in meters and IANA time zone into the app options. The app calculates sunrise and sunset locally. Update these options if the camera moves.

Generate a random token, for example 32 random bytes encoded as hex. Set it in the app’s `api_token` option and in Home Assistant’s `secrets.yaml` as `wittcam_api_token`. The integration uses the internal address `894a6dc5-wittcam:8098`. No LAN port is published.

## Hand off the archive

1. Stop any direct backup camera clients. Disable the old WittCam config entry and confirm the old recorder has stopped. Leave its files in place. Wait for any video in progress to finish.
2. Run [stage-archive.sh](stage-archive.sh) in Green’s Terminal & SSH app. It copies `/config/.storage/wittcam` into `/share/wittcam-import/archive` and checks the files against the original twice. Save the printed count and manifest digest.
3. Enable `active` and start the app again. Before it contacts the camera, it copies the files into private storage, verifies every file and publishes the archive at `/data/wittcam`. Compare the count and SHA-256 digest in the app log with step 2. A failed import stops startup. Investigate a leftover staging directory before retrying.
4. Load the matching integration, restart Core and enable the config entry. Check **Last capture**, view the camera and select a day with photos under **Cameras → Balcony**. Choose **Create time-lapse** and play the result.
5. Keep the original backup. After verification, retire the temporary transfer copy. Later app starts use the private archive and do not reimport. Include the app in encrypted backups. Configuration backups alone no longer contain new originals.

## Recovery

If activation fails, stop the app before bringing the previous recorder back. Preserve the app data, including any new photos, before uninstalling or restoring anything. A rollback to the former integration needs the former configuration and a Core restart. The old recorder cannot see new photos in app storage.

## Connect the renderer

Green does not render videos itself. Without a renderer the app still takes photos, and new videos wait.

1. Start the app. It makes its own key on first start and prints **This app's certificate, for the renderer to trust** in the log. The certificate is public. The key stays in `/data/wittcam/render-client.pem` on Green.
2. Give that certificate to the [renderer](../wittcam-renderer) and deploy it.
3. Set `renderer_url` to the renderer's address, such as `https://host:8443`. Set `renderer_certificate` to the renderer's own certificate. Restart the app.

Each side accepts only the other's exact certificate. To replace the app's key, delete the file, restart the app and repeat these steps.

## Operation

The app serializes camera requests and shares snapshots for up to ten seconds. Preview works after sunset. Capture never waits for videos. New captures pause when a write would leave less than 5 GiB free.

Videos wait in `/data/wittcam/queue.sqlite3`. Each entry lists its exact photos in order, so a restart or an outage never changes a video. The current render finishes first, then a custom export, then daily videos from the oldest day, then plant growth.

- **The renderer is down or restarts.** The video stays in the queue. The app tries again after 15 seconds and then less often, up to every 5 minutes. A new export tries at once. Green never renders in its place.
- **The app restarts.** It asks the renderer about the last video and picks up the result if it is ready.
- **A render fails.** An export is tried three times and then reported as failed. A daily or growth video is tried again every hour, and other videos go on. The error appears under **Archive error**, as does an outage of more than a day.
- **The published video** is replaced only after the new one arrived complete. The renderer decodes it and counts the frames. The app checks that count, the size and the SHA-256.

Photos that a waiting video needs are kept past their year, unless less than 5 GiB is free. A daily video that has waited for 30 days is dropped, because it would expire at once.

An unreadable queue is renamed to `queue.sqlite3.unreadable` and a new one starts. Daily and growth videos are queued again from the photos. Start a custom export again yourself.

To go back to version 1.2.0, install it again. It ignores the queue and renders on Green.

When a verified legacy daily video and retained near-noon JPEG are still available, maintenance recovers that date if it has no daylight originals. It trims the leading and trailing dark frames using brightness and stores recovered frames in their original video order under `/data/wittcam/recovered`. A manifest records the source hash and frame indices. Exact capture timestamps are unavailable. The calendar marks these dates and one-photo-per-day exports use the retained near-noon JPEG. Recovered dates follow the same 365-day retention as originals. Failed recovery leaves its source video in place for retry.
