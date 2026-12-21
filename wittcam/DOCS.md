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

## Operation

The app serializes camera requests and shares snapshots for up to ten seconds. Preview works after sunset. Capture runs independently of daily, growth and custom video jobs. A failed custom export retains the last verified video. New captures pause when a write would leave less than 5 GiB free.

When a verified legacy daily video and retained near-noon JPEG are still available, maintenance recovers that date if it has no daylight originals. It trims the leading and trailing dark frames using brightness and stores recovered frames in their original video order under `/data/wittcam/recovered`. A manifest records the source hash and frame indices. Exact capture timestamps are unavailable. The calendar marks these dates and one-photo-per-day exports use the retained near-noon JPEG. Recovered dates follow the same 365-day retention as originals. Failed recovery leaves its source video in place for retry.
