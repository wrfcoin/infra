# Enabled optional scrape jobs

Prometheus loads every `*.yml` here (`scrape_config_files` in `prometheus.testnet.yml`).
The repo ships none. To enable one, copy it from `../prometheus-scrape.optional/` and reload
Prometheus. Each optional job has its own alert rule in `alert-rules.yml` (group
`optional_probes`), which has no series and so never fires while the job is absent.
