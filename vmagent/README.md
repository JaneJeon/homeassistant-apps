# VictoriaMetrics Agent

Runs vmagent 1.153.0 on the Green. It scrapes Home Assistant and other apps, accepts metrics that apps push to it on port 8429, and forwards everything to a VictoriaMetrics database elsewhere. While that database is unreachable it keeps the samples on disk, up to a limit, and sends them when it returns.

It stores no history and answers no queries. Dashboards and sensors read from the database it forwards to.
