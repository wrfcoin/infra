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

## Candidate 111 checks

A labelled 111 job needs two independently verifiable physical collection paths. Include both `liveness` and `collector_paths` in its exporter's explicit `EXPORTER_CHECKS`. Pin `WRFCOIN_GENESIS_HASH` to the actual first block. Supply `COLLECTOR_STATIONS` through protected operator configuration with the shape `A=<first>,B=<second>`. Demonstrate that each selected observation source depends on its intended collector and that a second route cannot keep that source alive after the interruption. Use a different registration per path. Never expose those registrations, senders or request URLs in alert labels or runbooks. The existing sender-based watch can still serve as a supplementary signal.

The opt-in check uses the node’s limited Reader API. On each poll it compares the reported identity, tip, block hash and a bounded 32-block observation window for both sources. It scans at most four pages per source, including offsets within a busy block. A bad identity, incomplete or changing tail, missing gauge, mismatched station or inactive check is a monitoring gap. Late or absent observations on a moving chain are a separate alert. Lack of work on a stopped chain is handled by the chain rules. The watch reports observation arrival. It cannot prove reward, oracle approval or finality.

Targets without a `bft_expected` label are expected to finalize. Set `bft_expected="false"` only on a chain where finality is off, and remove it before switching finality on. For chain 111, apply the opt-out to both node and associated exporter scrape targets so the exporter does not imply an expected BFT node. Check every expected producer's raw BFT height, active flag and last-advance series. `ChainRawFinalityMissing` detects missing data on previously scraped 111 targets. The existing stall and inert alarms distinguish a stopped clock from a clock that never started. Check the expected target roster separately because a target never scraped cannot be inferred from history alone.

Use `promtool test rules alert-rules-collector-paths.test.yml` from this directory's parent to test the rules locally. Confirm both firing and resolved notifications with a real independent receiver and a timed, isolated interruption of each path before claiming service coverage. Restore the first path before testing the next. Do not infer arrival on a phone from a rule evaluation, HTTP response or local forwarding test.
