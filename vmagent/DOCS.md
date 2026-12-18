# Configuration

- `remote_write_url`: where the metrics go, as a full remote-write address, for example `http://metrics.home.arpa:8428/api/v1/write`. Required.
- `buffer_megabytes`: how much disk the app may use to hold samples while that address is unreachable. Defaults to 512, which is also vmagent's minimum. Past the limit the oldest samples are dropped. The buffer is in the app's private storage and stays out of backups.
- `homeassistant_url`: Home Assistant's host and port, for example `homeassistant:8123`. Leave it empty to skip scraping Home Assistant.
- `homeassistant_token`: a long-lived access token for Home Assistant's `/api/prometheus`. Required when `homeassistant_url` is set. It is written to a file inside the container that only lasts while the container runs, and never appears on the command line.
- `homeassistant_https`, `homeassistant_scrape_interval`, `homeassistant_scrape_timeout`: the same meaning as the VictoriaMetrics app's Home Assistant scrape options.
- `scrape_jobs`: other targets to scrape. Each has a `job_name` and a `target` (host and port), and may set `scrape_interval`, `scrape_timeout` and `metrics_path`. The Xfinity gateway app is `job_name: xb3-telemetry`, `target: 894a6dc5-xb3-telemetry:19090`, `scrape_interval: 5s`, `scrape_timeout: 3s`.

Scrape files in the app's configuration folder (`/config/*.yaml` and `/config/*.yml` inside the container) are also loaded, as in the VictoriaMetrics app.

## Pushing metrics to it

Other apps on the Green reach it at `http://894a6dc5-vmagent:8429`. It accepts the same write paths as VictoriaMetrics, including `/api/v1/import/prometheus` and `/api/v1/import`, and forwards what it receives. Port 8429 is not published on the Green's own address unless you turn it on in the app's network settings. It has no login.

## Checking it

`http://894a6dc5-vmagent:8429/targets` lists each scrape target and its last result. `/metrics` has `vmagent_remotewrite_pending_data_bytes`, which is above zero while samples wait for the database.
