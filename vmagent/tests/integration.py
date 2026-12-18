#!/usr/bin/env python3
"""Runs the built vmagent image beside a throwaway VictoriaMetrics and checks
that scraped and pushed samples both arrive.

    docker build -t vmagent-test vmagent
    TEST_VMAGENT_IMAGE=vmagent-test python3 vmagent/tests/integration.py
"""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import uuid

IMAGE = os.environ["TEST_VMAGENT_IMAGE"]
SINK_IMAGE = "victoriametrics/victoria-metrics:v1.153.0"
TOKEN = "integration-token"


def docker(*args, **kwargs):
    return subprocess.run(["docker", *args], check=True, text=True, capture_output=True, **kwargs).stdout


def fetch(network, url, data=None):
    args = ["run", "--rm", "--network", network, "curlimages/curl:8.11.1", "--no-progress-meter", "--fail"]
    args += ["-X", "POST", "--data-binary", data, url] if data is not None else ["-X", "GET", url]
    return docker(*args)


def count(network, sink, query):
    args = ["run", "--rm", "--network", network, "curlimages/curl:8.11.1", "--no-progress-meter", "--fail"]
    args += ["-X", "POST", "--data-urlencode", f"query={query}", f"http://{sink}:8428/api/v1/query"]
    result = json.loads(docker(*args))["data"]["result"]
    return int(result[0]["value"][1]) if result else 0


def main():
    name = "vmagent-it-" + uuid.uuid4().hex[:8]
    sink, agent = name + "-sink", name + "-agent"
    options = {
        "remote_write_url": f"http://{sink}:8428/api/v1/write",
        "buffer_megabytes": 512,
        # The sink stands in for Home Assistant. It has no /api/prometheus, so
        # the scrape fails, but the job runs with the token in its config.
        "homeassistant_url": f"{sink}:8428",
        "homeassistant_token": TOKEN,
        "homeassistant_https": False,
        "scrape_jobs": [{"job_name": "sink", "target": f"{sink}:8428", "scrape_interval": "2s", "scrape_timeout": "1s"}],
    }
    with tempfile.TemporaryDirectory() as data:
        Path(data, "options.json").write_text(json.dumps(options))
        os.chmod(data, 0o777)
        docker("network", "create", name)
        try:
            docker("run", "-d", "--name", sink, "--network", name, SINK_IMAGE, "-retentionPeriod=1d")
            docker("run", "-d", "--name", agent, "--network", name, "-v", f"{data}:/data", IMAGE)
            deadline = time.time() + 90
            scraped = pushed = home_assistant = 0
            sent = False
            while time.time() < deadline and not (scraped and pushed and home_assistant):
                time.sleep(3)
                try:
                    if not sent:
                        fetch(name, f"http://{agent}:8429/api/v1/import/prometheus?extra_label=job=pushed", "integration_pushed_sample 42\n")
                        sent = True
                    scraped = count(name, sink, 'count(up{job="sink"})')
                    pushed = count(name, sink, 'count(integration_pushed_sample{job="pushed"})')
                    home_assistant = count(name, sink, 'count(up{job="home-assistant"})')
                except subprocess.CalledProcessError:
                    continue
            logs = subprocess.run(["docker", "logs", agent], text=True, capture_output=True)
            assert scraped == 1, f"scraped samples did not arrive\n{logs.stderr[-2000:]}"
            assert pushed == 1, f"pushed sample did not arrive\n{logs.stderr[-2000:]}"
            assert home_assistant == 1, f"the Home Assistant job did not run\n{logs.stderr[-2000:]}"
            assert TOKEN not in logs.stderr + logs.stdout
            command = docker("inspect", "--format", "{{json .Args}}", agent) + docker("top", agent)
            assert TOKEN not in command
            mode = docker("exec", agent, "stat", "-c", "%a", "/tmp/promscrape.json").strip()
            assert mode == "600", f"scrape config mode is {mode}"
            print("ok: scraped and pushed samples arrived; the token is in no argument or log line")
        finally:
            subprocess.run(["docker", "rm", "-f", sink, agent], capture_output=True)
            subprocess.run(["docker", "network", "rm", name], capture_output=True)


if __name__ == "__main__":
    main()
