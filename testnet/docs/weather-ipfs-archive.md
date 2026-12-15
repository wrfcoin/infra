# Opt-in daily weather archive worker

This overlay depends on the reviewed `ipfs-storage` base profile and the backend daily temperature archive worker. Merge those before this image-entry change: the ordinary backend image build requires the worker source file.

The backend image bundles `server/weather-ipfs-archive-worker.ts` as `dist/weather_ipfs_archive.cjs` and creates `/app/weather-archive` before assigning app ownership to uid/gid 1001. An empty named receipt volume inherits that mount point's ownership. Existing volumes must already be writable by 1001:1001; operators should verify volume ownership before owner-approved enablement.

`testnet/docker-compose.weather-archive.yml` defines the separate `weather-archive` profile. It starts only when an owner explicitly includes the overlay and enables both `ipfs-storage` and `weather-archive`. Default and full startup do not enable it. The worker waits for `db-migrate` to complete successfully; this overlay requires migration0028 in that image's freshness check so an older image cannot satisfy the barrier. The worker exposes no host port, serves no `/health` endpoint and disables the backend image's API healthcheck; when `WRFCOIN_WEATHER_ARCHIVE_METRICS_PORT` is set (default `9196` in the compose overlay, internal Docker network only), it serves read-only Prometheus gauges on `GET /metrics`. To enable the warning-level `WeatherDailyReleaseStale` (36 h) and sweep alerts on a host running this profile, copy `testnet/prometheus-scrape.optional/weather-archive.yml` into `testnet/prometheus-scrape.d/`. Hosts without that file never scrape the worker and never fire archive alerts. On a fresh chain whose release table is legitimately empty until a cell reaches 5 contributors, `WeatherDailyReleaseStale` stays quiet until the first non-null daily release exists, while sweep and scrape alerts remain active immediately.

It reads existing public releases through a PostgreSQL connection configured read-only with a five-second statement timeout. It records each first daily snapshot's acknowledged CID in `weather-ipfs-receipts`, mounted at `/app/weather-archive`, and retries unavailable days on hourly sweeps. The latest 14 published days are considered; older dates require an explicit UTC date argument. Retain and back up this volume together with Kubo data. Published coordinates are integer tenths; fine coordinates and contributor identities are excluded. Temperature summaries retain the existing 0.5C/count-bucket policy. Suppressed cells are omitted completely so their presence remains indistinguishable from absent cells; all-suppressed days create no archive.

Owner deployment procedure: rebuild the reviewed backend and storage-node images, apply backend migration `0028_weather_archive_day_index` after the existing release-table migration, check volume ownership, then decide whether to include the overlay and profiles. The new index is required before worker enablement and its build blocks table writes during the migration transaction. This PR runs no deployment and changes no release pin or schedule. The legacy mock service's retirement remains backend#1117's prerequisite decision.

Render only, without env-file contents or daemon access:

```sh
docker compose --env-file /dev/null -f testnet/docker-compose.testnet.yml -f testnet/docker-compose.weather-archive.yml --profile ipfs-storage --profile weather-archive config --no-interpolate
docker compose --env-file /dev/null -f testnet/docker-compose.testnet.yml -f testnet/docker-compose.weather-daily-release.yml --profile weather-daily-release config --no-interpolate
pytest -q scripts/tests/test_weather_archive_profile.py
```

## Opt-in on-chain daily release materializer

`testnet/docker-compose.weather-daily-release.yml` defines the separate, default-OFF `weather-daily-release` profile bundling `server/weather-daily-release-worker.ts` as `dist/weather_daily_release.cjs`. It reads finalized on-chain observations from the node's internal Reader-gated `/transactions/contributions/observations` cursor (requires a node release containing `core4#304`), enforces the `0.1°` cell and `5`-distinct-owner privacy rule, and writes immutable daily summaries into `weather_temperature_daily_release` while `weather-ipfs-archive` stays strictly read-only.

### Enablement checklist

- [ ] Verify the node release includes core4#304. Confirm the daily worker has a **non-empty** Reader token (`WRFCOIN_READER_TOKEN`) and that the internal observations endpoint accepts it. Keep credentials and response data out of logs and tickets.
- [ ] Check the migration image and database. Apply `0051_weather_daily_release_cursor` and verify the `weather_daily_release_cursor` table exists before starting the worker. If combining the archive and daily release overlays, put the daily release overlay last so its migration requirement wins over 0028. The migration image checks the final journal tag exactly.
- [ ] Use a backend build with the writer selector and the read-only fallback warning (backend#151). Including the daily release overlay sets the HTTP backend's writer to `onchain` even if its worker profile is off. Recreate the backend with that overlay and confirm the route is read-only **before** starting the worker. Starting only the worker leaves an already running backend unchanged.
- [ ] Enable exactly one daily release worker with the `weather-daily-release` profile. Verify that it can advance its cursor through finalized observations. On a fresh chain the privacy threshold can leave the release table empty. The IPFS archive only reads that table.
- [ ] Check that Prometheus scrapes Promtail and that `WeatherDailyReleaseWriterInvalid` is quiet. A single rejected writer configuration on the HTTP route triggers this warning. Check the writer selector and enable flag together. Correct the configuration, recreate the affected service and verify the writer and cursor again. The log counter expires after five idle minutes, so a cleared warning alone does not prove recovery.

To return to the legacy writer, stop the daily release worker first. Then remove its overlay and profile, restore the legacy selector and recreate the HTTP backend. Never run both writers during a transition.
