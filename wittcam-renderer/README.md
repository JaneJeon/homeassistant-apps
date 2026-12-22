# WittCam renderer

Turns photos from the [WittCam app](../wittcam) into videos on the Kubernetes cluster, because FFmpeg is slow on Home Assistant Green. It is not a Home Assistant app. The [home repository](https://github.com/JaneJeon/home) deploys it.

The app sends one job at a time: a short manifest and the photos in order. The renderer encodes them as 1600×1200 H.264, decodes the result to count its frames and keeps it until the app has fetched it. It then deletes everything. The API is described at the top of [renderer.py](renderer.py).

The app owns the queue, the photos and the published videos. The renderer keeps nothing, so it can be stopped at any time. The app sends the job again.

## What it accepts

- Only the client certificates in `client.crt`. There is no certificate authority and no password.
- Only a frame rate of 4 or 12, photo sizes and an output limit. A job cannot name files or pass options to FFmpeg.
- One job of up to 12 GiB, with photos of up to 8 MiB each.

It never contacts anything. It logs job numbers, counts, sizes and times, not photos.

## Run it

| Setting                             | Meaning                                                         |
| ----------------------------------- | --------------------------------------------------------------- |
| `/tls/tls.crt`, `/tls/tls.key`      | The renderer's own certificate and key                          |
| `/tls/client.crt`                   | The certificates of the apps that may use it                    |
| `/scratch`                          | Writable space for one job, emptied at every start              |
| `THREADS`                           | FFmpeg threads, 4 by default                                    |
| `MAX_JOB_BYTES`, `MAX_OUTPUT_BYTES` | Limits, 12 GiB and 3 GiB by default. `/scratch` must hold both. |

Port 8443 serves the API. Port 8080 answers only `/health`, without a certificate. The container runs as user 65532 and needs a writable `/scratch` and nothing else.

## Change it

```sh
python -m unittest discover -s tests
```

This needs FFmpeg, OpenSSL and the packages in `wittcam/rootfs/requirements.txt`. It also joins the real app to the real renderer. Raise `VERSION` to publish a new image when the change is merged to `master`.
