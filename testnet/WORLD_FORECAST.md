# World forecast

People outside the United States get a 5-day forecast from NOAA's free world model (GFS). It has three parts, and each
one is off until it is switched on:

| Part | Switch |
|---|---|
| The job that fetches the data (`world-forecast`) | `docker-compose.world-forecast.yml` and the profile `world-forecast` |
| The backend's answer, `GET /api/weather/world/<lat,lon>` | `WORLD_FORECAST_ENABLED=true` |
| The website's page | the build switch `VITE_ENABLE_WORLD_FORECAST=true` |

The job has no login, no secrets and no open port, and it sits in its own network, apart from the other services. It
writes only to its own folder, which the backend can read but not change. A visitor never starts a download.

**It needs:** outgoing HTTPS to `noaa-gfs-bdp-pds.s3.amazonaws.com`; about 0.8 GB of disk while a new forecast replaces
the old one, plus the reserve `WORLD_FORECAST_KEEP_FREE_GB` (5 GB unless changed); up to 512 MB of memory.

## Switching it on, in this order

1. Build or load both images: the backend (a version with `server/routes/world-forecast-routes.ts`) and
   `wrfcoin/world-forecast:testnet-local`.
2. Start the job **before** the backend is recreated with this overlay. The first container that uses the new, empty
   folder decides who owns it, and the job must be able to write there.
   Use the complete file set of the deployment, plus the overlay:

   ```bash
   docker compose <all files of this deployment> -f testnet/docker-compose.world-forecast.yml \
     --profile world-forecast up -d --no-deps world-forecast
   docker logs -f wrfcoin-testnet-world-forecast   # wait for "Serving the run of ..."
   ```

   The first forecast takes a few minutes, when NOAA has a finished one.
3. Set `WORLD_FORECAST_ENABLED=true` and recreate the backend, with the overlay in its file set.
   Check: `curl http://127.0.0.1:4001/api/weather/world/35.7,139.7` answers 200 with `"old":false`.
4. Load the edge rule for `/api/weather/world/` and check the same address through the public site.
5. Copy `prometheus-scrape.optional/world-forecast.yml` to `prometheus-scrape.d/`, then restart blackbox-exporter
   (it has a new module) and reload Prometheus.
6. Last: build and release the website with `VITE_ENABLE_WORLD_FORECAST=true`.

Keep the overlay and the profile in the deployment's normal file set. Otherwise the next `up` recreates the backend
without the folder, and the forecast is gone.

## When something is wrong

| What you see | What it means |
|---|---|
| Alert `WorldForecastMissingOrOld` | For 30 minutes there has been no forecast, or only one older than 18 hours. Read `docker logs wrfcoin-testnet-world-forecast`. |
| "Too little free space" in the log | The old forecast stays. Free some disk space; the job tries again by itself. |
| "The world forecast was not updated" in the log | NOAA was late or a download failed. The old forecast stays, and the job tries again after 1, 2, 4 and then every 6 hours. |
| The container is `unhealthy` | The same as the alert, seen from the job. |

The page says how old a late forecast is, and shows nothing once it is older than 36 hours.

## Switching it off

Go backwards: the website, the backend, then the job (`docker compose ... stop world-forecast`, and take the profile
away). The data can be deleted at any time: the job fetches it again.
