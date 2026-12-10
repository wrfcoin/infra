#!/usr/bin/env node

/**
 * SDR Ingest Service — RTL-SDR enrichment prototype
 *
 * Ingests RTL-SDR weather packets, normalizes to WRF schema, and submits
 * to the WRF weather ingestion endpoint. Experimental/enrichment-only —
 * not a blockchain peer.
 *
 * Usage:
 *  - With rtl_433 installed: ./sdr-ingest.js
 *  - Fixture mode (development): SDR_FIXTURE_FILE=/path/to/fixture.json ./sdr-ingest.js
 *
 * Environment:
 *  - SDR_FIXTURE_FILE: Path to JSON fixture file of captured rtl_433 output (optional)
 *  - WRF_INGEST_URL: Target WRF ingestion endpoint (default: http://localhost:8080/ingest)
 *  - SDR_POLL_INTERVAL: rtl_433 poll interval in seconds (default: 5)
 *  - SDR_PROTOCOLS: Comma-separated list of allowed protocols (default: acurite,oregon,fine_offset)
 *  - SDR_FREQUENCY: rtl_433 receive frequency, passed as -f (default: 433.92M; US Fine Offset/Ambient: 915M)
 *  - SDR_DEVICE: rtl_433 device, passed as -d: ':<serial>' (recommended) or an index (default: unset = first dongle)
 *  - SDR_OWNER_DEVICE_IDS: Comma-separated '<model>:<id>' of the owner's own stations (default: empty = forward nothing)
 *  - SDR_DECODERS: Comma-separated rtl_433 -R decoder numbers (default: 40,12,32,155,78; empty = rtl_433 defaults)
 *  - LOG_LEVEL: debug|info|warn|error (default: info)
 *  - PORT: Health check port (default: 9000)
 */

const http = require('http');
const { spawn } = require('child_process');
const fs = require('fs');
const path = require('path');

const PORT = process.env.PORT || 9000;
const WRF_INGEST_URL = process.env.WRF_INGEST_URL || 'http://localhost:8080/ingest';
const SDR_POLL_INTERVAL = parseInt(process.env.SDR_POLL_INTERVAL || '5');
const SDR_FIXTURE_FILE = process.env.SDR_FIXTURE_FILE;
const ALLOWED_PROTOCOLS = (process.env.SDR_PROTOCOLS || 'acurite,oregon,fine_offset').split(',');
const LOG_LEVEL = process.env.LOG_LEVEL || 'info';
// Owner ruling 2026-12-10: only the owner's own stations are ever forwarded.
// Neighbours' stations are never submitted, published or paid. Empty = forward nothing.
const OWNER_DEVICE_IDS = process.env.SDR_OWNER_DEVICE_IDS || '';

// rtl_433 decoder numbers, from rtl_433's README protocol list (`rtl_433 -R help`):
//   40  Acurite 592TXR / 5n1 / 3n1 / Atlas      (model "Acurite-5n1", ...)
//   12  Oregon Scientific Weather Sensor         (model "Oregon-WGR968", "Oregon-WGR800", ...)
//   32  Fine Offset WH1080/WH3080 (OOK)          (model "Fineoffset-WHx080")
//  155  Fine Offset WH1080/WH3080 (FSK)          (model "Fineoffset-WHx080")
//   78  Fine Offset WH24/WH65 (incl. 915 MHz WH65B arrays sold as Ambient WS-2902)
const DEFAULT_DECODERS = '40,12,32,155,78';

/**
 * Build the rtl_433 argument list from the environment.
 * Never pass `-R 0` (disables every decoder) or `-a` (rtl_433 exits unless it is 42).
 */
function buildRtl433Args(env = process.env) {
  const args = ['-F', 'json'];
  const device = (env.SDR_DEVICE || '').trim();
  if (device) args.push('-d', device);
  args.push('-f', (env.SDR_FREQUENCY || '').trim() || '433.92M');
  const decoders = (env.SDR_DECODERS === undefined ? DEFAULT_DECODERS : env.SDR_DECODERS)
    .split(',')
    .map((d) => d.trim())
    .filter(Boolean);
  for (const d of decoders) {
    if (!/^[1-9][0-9]*$/.test(d)) throw new Error(`SDR_DECODERS: not a decoder number: ${d}`);
    args.push('-R', d);
  }
  return args;
}

/**
 * Protocol family key for an rtl_433 line. Live rtl_433 JSON carries `model`
 * (e.g. "Acurite-5n1", "Fineoffset-WHx080"), not a `protocol` name; fixtures carry `protocol`.
 */
function protocolKey(obs) {
  const name = typeof obs.protocol === 'string' ? obs.protocol : obs.model;
  if (typeof name !== 'string') return '';
  return name.toLowerCase().replace(/[^a-z0-9]/g, '');
}

// Health tracking
let lastSuccessfulIngest = Date.now();
let ingestCount = 0;
let errorCount = 0;

// Logger
const logger = {
  debug: (msg) => LOG_LEVEL === 'debug' && console.log(`[DEBUG] ${msg}`),
  info: (msg) => console.log(`[INFO] ${msg}`),
  warn: (msg) => console.warn(`[WARN] ${msg}`),
  error: (msg) => console.error(`[ERROR] ${msg}`),
};

/**
 * Normalize RTL-SDR observation to WRF schema
 */
function normalizeToWRF(sdrObs) {
  const wrf = {
    timestamp: sdrObs.time || new Date().toISOString(),
    source: {
      type: 'sdr',
      device_id: sdrObs.id || sdrObs.model || 'unknown',
      protocol: (typeof sdrObs.protocol === 'string' && sdrObs.protocol) || sdrObs.model || 'unknown',
      rssi: sdrObs.rssi !== undefined ? sdrObs.rssi : null,
    },
    observations: {},
  };

  // Protocol-specific field mapping
  const key = protocolKey(sdrObs);
  if (key.startsWith('acurite')) {
    wrf.observations = {
      temperature_c: sdrObs.temperature_C || null,
      humidity: sdrObs.humidity || null,
      battery: sdrObs.battery_ok !== undefined ? sdrObs.battery_ok : null,
    };
  } else if (key.startsWith('oregon')) {
    wrf.observations = {
      temperature_c: sdrObs.temp_c || sdrObs.temperature_C || null,
      humidity: sdrObs.humidity || null,
      pressure_mb: sdrObs.pressure_mb || null,
      battery: sdrObs.battery_ok !== undefined ? sdrObs.battery_ok : null,
    };
  } else if (key.startsWith('fineoffset')) {
    wrf.observations = {
      temperature_c: sdrObs.temp_c || sdrObs.temperature_C || null,
      humidity: sdrObs.humidity || null,
      wind_speed_ms: sdrObs.wind_avg_m_s || null,
      wind_direction_deg: sdrObs.wind_dir_deg || null,
      rain_mm: sdrObs.rain_mm || null,
      battery: sdrObs.battery_ok !== undefined ? sdrObs.battery_ok : null,
    };
  } else {
    // Generic mapping
    wrf.observations = {
      temperature_c: sdrObs.temperature_C || sdrObs.temp_c || null,
      humidity: sdrObs.humidity || null,
    };
  }

  return wrf;
}

/**
 * Filter observation by allowed protocols
 */
function isAllowedProtocol(obs, allowed = ALLOWED_PROTOCOLS) {
  const key = protocolKey(obs || {});
  if (!key) return false;
  return allowed
    .map((p) => p.toLowerCase().replace(/[^a-z0-9]/g, ''))
    .some((p) => p && key.startsWith(p));
}

/**
 * Parse SDR_OWNER_DEVICE_IDS ('<model>:<id>,...') into a set of exact keys.
 */
function ownerDeviceKeys(list) {
  return new Set(
    String(list || '')
      .split(',')
      .map((k) => k.trim())
      .filter((k) => k.includes(':')),
  );
}

/**
 * Forward only a supported-protocol line from a device the owner listed, matched
 * exactly on rtl_433's model and id. Everything else (neighbours) is dropped.
 */
function shouldForward(obs, ownerIds = OWNER_DEVICE_IDS, allowed = ALLOWED_PROTOCOLS) {
  if (!obs || !isAllowedProtocol(obs, allowed)) return false;
  if (typeof obs.model !== 'string' || obs.id === undefined || obs.id === null) return false;
  return ownerDeviceKeys(ownerIds).has(`${obs.model}:${obs.id}`);
}

/**
 * Ingest observation to WRF endpoint
 */
async function ingestToWRF(wrfObs) {
  try {
    const payload = JSON.stringify(wrfObs);
    const [urlBase, query] = WRF_INGEST_URL.split('?');
    const url = new URL(urlBase);

    const options = {
      hostname: url.hostname,
      port: url.port || (url.protocol === 'https:' ? 443 : 80),
      path: url.pathname + (query ? `?${query}` : ''),
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Content-Length': Buffer.byteLength(payload),
        'User-Agent': 'sdr-ingest-service/1.0',
      },
    };

    return new Promise((resolve, reject) => {
      const req = http.request(options, (res) => {
        let body = '';
        res.on('data', (chunk) => {
          body += chunk;
        });
        res.on('end', () => {
          if (res.statusCode >= 200 && res.statusCode < 300) {
            ingestCount++;
            lastSuccessfulIngest = Date.now();
            logger.debug(`Ingest success (${res.statusCode}): ${body.slice(0, 100)}`);
            resolve({ success: true, status: res.statusCode });
          } else {
            errorCount++;
            logger.warn(`Ingest failed (${res.statusCode}): ${body.slice(0, 200)}`);
            reject(new Error(`HTTP ${res.statusCode}`));
          }
        });
      });

      req.on('error', (err) => {
        errorCount++;
        logger.error(`Ingest request error: ${err.message}`);
        reject(err);
      });

      req.write(payload);
      req.end();
    });
  } catch (err) {
    errorCount++;
    logger.error(`Ingest error: ${err.message}`);
    throw err;
  }
}

/**
 * Read fixture file (development/testing mode)
 */
async function readFixtureMode() {
  try {
    if (!fs.existsSync(SDR_FIXTURE_FILE)) {
      logger.error(`Fixture file not found: ${SDR_FIXTURE_FILE}`);
      return [];
    }

    const content = fs.readFileSync(SDR_FIXTURE_FILE, 'utf8');
    const lines = content.trim().split('\n');
    const observations = [];

    for (const line of lines) {
      try {
        const obs = JSON.parse(line);
        if (shouldForward(obs)) {
          observations.push(obs);
        }
      } catch (e) {
        logger.debug(`Failed to parse fixture line: ${e.message}`);
      }
    }

    logger.info(`Loaded ${observations.length} observations from fixture`);
    return observations;
  } catch (err) {
    logger.error(`Fixture read error: ${err.message}`);
    return [];
  }
}

/**
 * Stream and parse rtl_433 output
 */
async function streamRTL433() {
  return new Promise((resolve, reject) => {
    const rtl = spawn('rtl_433', buildRtl433Args());

    const observations = [];
    let buffer = '';

    rtl.stdout.on('data', (data) => {
      buffer += data.toString();
      const lines = buffer.split('\n');
      buffer = lines.pop(); // Keep incomplete line in buffer

      for (const line of lines) {
        if (!line.trim()) continue;
        try {
          const obs = JSON.parse(line);
          if (shouldForward(obs)) {
            observations.push(obs);
            logger.debug(`Received: ${obs.protocol} / ${obs.model} (#${obs.id || '?'})`);
          }
        } catch (e) {
          logger.debug(`Parse error: ${e.message}`);
        }
      }
    });

    rtl.stderr.on('data', (data) => {
      logger.warn(`rtl_433: ${data.toString().trim()}`);
    });

    rtl.on('error', (err) => {
      logger.error(`rtl_433 spawn error: ${err.message}`);
      reject(err);
    });

    rtl.on('close', (code) => {
      logger.info(`rtl_433 exited with code ${code}, collected ${observations.length} observations`);
      resolve(observations);
    });

    // Timeout after poll interval
    setTimeout(() => {
      rtl.kill('SIGTERM');
    }, SDR_POLL_INTERVAL * 1000);
  });
}

/**
 * Main ingest loop
 */
async function ingestLoop() {
  while (true) {
    try {
      const observations = SDR_FIXTURE_FILE
        ? await readFixtureMode()
        : await streamRTL433();

      for (const obs of observations) {
        try {
          const wrfObs = normalizeToWRF(obs);
          await ingestToWRF(wrfObs);
          logger.info(`Ingested: ${wrfObs.source.protocol} (${wrfObs.source.device_id})`);
        } catch (err) {
          logger.error(`Failed to ingest observation: ${err.message}`);
        }
      }

      if (!SDR_FIXTURE_FILE) {
        // In live mode, wait before next poll
        await new Promise((resolve) => setTimeout(resolve, SDR_POLL_INTERVAL * 1000));
      } else {
        // In fixture mode, exit after one pass
        logger.info('Fixture mode: processed all observations, exiting');
        break;
      }
    } catch (err) {
      logger.error(`Ingest loop error: ${err.message}`);
      // Continue on error
      await new Promise((resolve) => setTimeout(resolve, SDR_POLL_INTERVAL * 1000));
    }
  }
}

/**
 * Health check endpoint
 */
function startHealthCheck() {
  const server = http.createServer((req, res) => {
    if (req.url === '/health') {
      const isHealthy =
        Date.now() - lastSuccessfulIngest < 120000 && // Healthy if ingest in last 2 min
        ingestCount > 0;

      const status = {
        status: isHealthy ? 'healthy' : 'degraded',
        ingests: ingestCount,
        errors: errorCount,
        lastIngest: new Date(lastSuccessfulIngest).toISOString(),
        uptime: Math.floor((Date.now() - startTime) / 1000),
      };

      res.writeHead(isHealthy ? 200 : 503, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify(status));
    } else {
      res.writeHead(404);
      res.end('Not Found');
    }
  });

  server.listen(PORT, () => {
    logger.info(`Health check listening on port ${PORT}`);
  });

  return server;
}

// Main
const startTime = Date.now();

module.exports = { buildRtl433Args, isAllowedProtocol, shouldForward, normalizeToWRF, protocolKey };

if (require.main !== module) return;

logger.info('SDR Ingest Service starting...');
logger.info(`Mode: ${SDR_FIXTURE_FILE ? 'fixture' : 'live rtl_433'}`);
logger.info(`WRF endpoint: ${WRF_INGEST_URL}`);
logger.info(`Poll interval: ${SDR_POLL_INTERVAL}s`);
logger.info(`Allowed protocols: ${ALLOWED_PROTOCOLS.join(', ')}`);
logger.info(`Owner devices forwarded: ${ownerDeviceKeys(OWNER_DEVICE_IDS).size} (others dropped)`);

startHealthCheck();
ingestLoop().catch((err) => {
  logger.error(`Fatal error: ${err.message}`);
  process.exit(1);
});
