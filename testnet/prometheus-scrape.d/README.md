# Enabled optional scrape jobs

Prometheus loads every `*.yml` here (`scrape_config_files` in `prometheus.testnet.yml`).
The repo ships none. To enable one, copy it from `../prometheus-scrape.optional/` and reload
Prometheus. Each optional job has its own alert rule in `alert-rules.yml` (group
`optional_probes`), which has no series and so never fires while the job is absent.

## A second chain

To watch another chain from this Prometheus, add its node and its own `chain-ops-exporter`
(with `liveness` in `EXPORTER_CHECKS`) here, both with the same `chain` label. Leave this chain's
own targets unlabelled. Job names must be unique across all files, so set the `job` label the
alert rules expect by relabelling:

```yaml
scrape_configs:
  - job_name: wrfcoin-node-111
    metrics_path: /metrics
    bearer_token_file: /etc/prometheus/<token file for that node>
    static_configs:
      - targets: ["<node>:8556"]
        labels: {chain: "111"}
    relabel_configs:
      - {target_label: job, replacement: wrfcoin-node}
  - job_name: chain-ops-exporter-111
    static_configs:
      - targets: ["<exporter>:9202"]
        labels: {chain: "111"}
    relabel_configs:
      - {target_label: job, replacement: chain-ops-exporter}
```

The label turns on the `labelled_chain` rules in `alert-rules.yml`: `ChainDataMissing` (no
finality or block data for 5 minutes, also when a target disappears) and
`ChainCollectorInterrupted` (no reading for 10 minutes, for collectors that submit about every
5 minutes). Every other chain rule applies to it as well, and notifications name the chain.
