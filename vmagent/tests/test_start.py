"""Tests for the vmagent app's start script."""

import importlib.machinery
import importlib.util
import json
from pathlib import Path
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "rootfs/usr/local/bin/start-vmagent"
loader = importlib.machinery.SourceFileLoader("start_vmagent", str(SCRIPT))
spec = importlib.util.spec_from_loader(loader.name, loader)
start = importlib.util.module_from_spec(spec)
loader.exec_module(start)

HOME_ASSISTANT = {
    "homeassistant_url": "homeassistant:8123",
    "homeassistant_token": 'to"ken: with\nodd characters',
    "homeassistant_scrape_interval": "60s",
    "homeassistant_scrape_timeout": "15s",
}


class ScrapeConfig(unittest.TestCase):
    def test_home_assistant_job(self):
        job = start.scrape_config(HOME_ASSISTANT)["scrape_configs"][0]
        self.assertEqual(job["job_name"], "home-assistant")
        self.assertEqual(job["metrics_path"], "/api/prometheus")
        self.assertEqual(job["scheme"], "http")
        self.assertEqual(job["scrape_interval"], "60s")
        self.assertEqual(job["static_configs"], [{"targets": ["homeassistant:8123"]}])
        self.assertEqual(job["authorization"], {"credentials": HOME_ASSISTANT["homeassistant_token"]})

    def test_https(self):
        config = start.scrape_config({**HOME_ASSISTANT, "homeassistant_https": True})
        self.assertEqual(config["scrape_configs"][0]["scheme"], "https")

    def test_token_survives_serialising(self):
        text = json.dumps(start.scrape_config(HOME_ASSISTANT))
        token = json.loads(text)["scrape_configs"][0]["authorization"]["credentials"]
        self.assertEqual(token, HOME_ASSISTANT["homeassistant_token"])

    def test_home_assistant_needs_a_token(self):
        with self.assertRaises(ValueError):
            start.scrape_config({"homeassistant_url": "homeassistant:8123"})

    def test_no_home_assistant_job_without_a_url(self):
        self.assertEqual(start.scrape_config({})["scrape_configs"], [])

    def test_extra_jobs(self):
        config = start.scrape_config(
            {
                "scrape_jobs": [
                    {"job_name": "xb3-telemetry", "target": "894a6dc5-xb3-telemetry:19090", "scrape_interval": "5s", "scrape_timeout": "3s"},
                    {"job_name": "grafana", "target": "homeassistant:8080"},
                ]
            }
        )
        self.assertEqual(
            config["scrape_configs"],
            [
                {
                    "job_name": "xb3-telemetry",
                    "static_configs": [{"targets": ["894a6dc5-xb3-telemetry:19090"]}],
                    "scrape_interval": "5s",
                    "scrape_timeout": "3s",
                },
                {"job_name": "grafana", "static_configs": [{"targets": ["homeassistant:8080"]}]},
            ],
        )

    def test_duplicate_job_names_are_refused(self):
        with self.assertRaises(ValueError):
            start.scrape_config({**HOME_ASSISTANT, "scrape_jobs": [{"job_name": "home-assistant", "target": "x:1"}]})

    def test_included_files_and_defaults(self):
        config = start.scrape_config({})
        self.assertEqual(config["scrape_config_files"], ["/config/*.yaml", "/config/*.yml"])
        self.assertEqual(config["global"], {"scrape_interval": "1m", "scrape_timeout": "15s"})


class Arguments(unittest.TestCase):
    def test_arguments(self):
        args = start.arguments({"remote_write_url": "http://metrics.home.arpa:8428/api/v1/write", "buffer_megabytes": 1024})
        self.assertEqual(
            args,
            [
                "/vmagent-prod",
                "-promscrape.config=/tmp/promscrape.json",
                "-remoteWrite.url=http://metrics.home.arpa:8428/api/v1/write",
                "-remoteWrite.tmpDataPath=/data/buffer",
                "-remoteWrite.maxDiskUsagePerURL=1024MB",
                "-httpListenAddr=:8429",
            ],
        )

    def test_default_buffer(self):
        args = start.arguments({"remote_write_url": "https://example.invalid/api/v1/write"})
        self.assertIn("-remoteWrite.maxDiskUsagePerURL=512MB", args)

    def test_remote_write_url_is_required(self):
        for url in ("", None, "metrics.home.arpa:8428"):
            with self.assertRaises(ValueError):
                start.arguments({"remote_write_url": url})

    def test_token_is_not_an_argument(self):
        args = start.arguments({**HOME_ASSISTANT, "remote_write_url": "http://x/api/v1/write"})
        self.assertFalse(any(HOME_ASSISTANT["homeassistant_token"] in arg for arg in args))


if __name__ == "__main__":
    unittest.main()
