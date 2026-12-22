# 1.3.0

- Render all videos on the Kubernetes cluster instead of Green: custom exports, daily videos and plant growth. Set `renderer_url` and `renderer_certificate` first. Until then, new videos wait in the queue.
- Keep unfinished videos in a queue on disk. They survive restarts and outages, and start by themselves when the renderer is back.
- Render a custom export before waiting daily and plant growth videos.
- Cancel an export that has not started to render.
- Keep reporting the last finished export while the next one waits or renders.

# 1.2.0

- Recover older verified daylight footage from daily videos when individual photos were deleted.
- Mark recovered dates and include them in full-day exports.

# 1.1.0

- Show the Balcony calendar which dates have daylight photos and how many photos each day has.
- Check both dates again before creating a time-lapse. Days without photos between them are skipped.

# 1.0.0

- Move HP10 access, daylight capture, storage and video exports into the WittCam app.
- Verify the existing archive before the first camera request.
