# Xfinity Gateway Telemetry

TypeScript telemetry for the ARRIS TG1682P XB3 and TG4482A XB7. It records
individually timed IPv4 probes, passive gateway observations and retrieval
brackets for loss windows.
VictoriaMetrics scrapes `/metrics`; raw outcomes and snapshots use the existing
Vector → VictoriaLogs pipeline through app stdout.

See [DOCS.md](DOCS.md) for setup, metric meanings, and diagnostic limits.
