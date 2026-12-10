# Sentinel

Continuous RTSP camera recording with automatic cloud upload and retention management. Designed for theft-resistant backup — if your DVR/NVR is stolen, your footage is already in the cloud.

## Features

- **Theft-resistant**: short segments upload immediately; thief cutting power loses at most `segment_duration` seconds (default 60, range 30–3600)
- **Multi-camera**: 4+ cameras, each with independent upload pipeline
- **Multi-account**: Map cameras to different cloud accounts (any rclone-supported provider)
- **Token-auth RTSP links**: auto-refresh ephemeral vendor-cloud tokens (e.g. cloud-relay RTSPS links) on a schedule — see [Token Refresh](#token-refresh-for-auth-based-rtsp-links)
- **Plugins**: pipe any camera's live stream (video, audio, or both) into your own script/service on stdin — see [Plugins](#plugins)
- **Automatic cleanup**: Local segments are deleted immediately after a verified upload (no local copy kept); when a cloud account reaches `cloud_quota_percent` full, its oldest uploaded file is deleted before each new upload (1 delete per 1 upload keeps usage at the threshold)
- **Health monitoring**: HTTP health endpoint + Prometheus metrics
- **Systemd integration**: Auto-start, restart on failure, resource limits
- **rclone backend**: Supports 40+ cloud providers

## Architecture

```
┌─────────┐     ┌──────────────┐     ┌─────────┐     ☁️  Cloud
│ Camera  │────▶│  FFmpeg      │────▶│  Local  │────▶│  Storage
│ (RTSP)  │     │  Segmenter   │     │  Buffer │     │  (rclone)
└─────────┘     └──────────────┘     └─────────┘     └─────────┘
       │                │                   │
       │          N-sec chunks          Auto-delete
       │                │              after upload
       ▼                ▼                   ▼
   Camera 2        Camera 3            Camera 4
   (gdrive_2)      (gdrive_3)          (gdrive_4)
```

## Quick Start

### 1. Hardware Recommendations

- **Small single-board computer** + 32GB SD + USB-C power (hidden in ceiling)
- **Old smartphone** + a terminal app + USB-C power (built-in battery = UPS)
- **Thin client / mini PC** (more reliable, higher power)

### 2. Install

```bash
git clone https://example.com/sentinel.git
cd sentinel
chmod +x scripts/install.sh
sudo ./scripts/install.sh
```

**Requirements**: Python 3.9+ with the `sqlite3` module (the app stores its segment ledger in SQLite). `install.sh` installs these automatically; the app also checks at startup and prints the exact install command if anything is missing. The SQLite DB (`sentinel_db`) and its per-camera tables are created automatically on first run — no manual setup.

### 3. Configure rclone (one per camera/account)

```bash
rclone config        # run as the service user (the account you used with sudo in install.sh)
# Create one remote per camera, e.g. cam1_cloud, cam2_cloud, cam3_cloud, cam4_cloud
# Use the rclone backend type for your cloud provider
```

### 4. Configure cameras

`install.sh` seeds `/etc/sentinel/config.yaml` from `config/config.example.yaml` when it's missing (and symlinks it to `/opt/sentinel/config/config.yaml`). Re-running `install.sh` preserves an existing config — delete `/etc/sentinel/config.yaml` first if you want a fresh copy from the example. Edit it:

```bash
sudo nano /etc/sentinel/config.yaml
```

Example for 4 cameras, 4 cloud accounts:

```yaml
global:
    segment_duration: 60
    buffer_dir: "./data/buffer"
    max_buffer_mb: 500
    cloud_quota_percent: 90

accounts:
    cam1_cloud:
        type: "<rclone-backend-type>"
        remote_name: "cam1_cloud"
        path: "sentinel/cam1"
    cam2_cloud:
        type: "<rclone-backend-type>"
        remote_name: "cam2_cloud"
        path: "sentinel/cam2"
    # ... cam3, cam4

cameras:
    - id: "cam1"
      name: "Front Door"
      rtsp_url: "rtsp://user:pass@example.com:554/stream1"
      account: "cam1_cloud"
      enabled: true
    # ... cam2, cam3, cam4
```

### 5. Test & Start

```bash
# Test rclone connectivity
sudo -u <svc-user> /opt/sentinel/venv/bin/python -m src.main -c /etc/sentinel/config.yaml --test-rclone

# Start service
sudo systemctl enable --now sentinel

# Monitor
sudo journalctl -u sentinel -f
```

### 6. Verify

```bash
# Health check
curl http://localhost:9871/health | jq

# Metrics (Prometheus format)
curl http://localhost:9871/metrics
```

## Configuration Reference

### Global Settings

| Key                   | Default         | Description                                                                                                                                             |
| --------------------- | --------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `segment_duration`    | 60              | Segment (buffer) length in seconds; must be 30–3600                                                                                                     |
| `buffer_dir`          | `./data/buffer` | Local temp storage (project-relative, no root needed)                                                                                                   |
| `max_buffer_mb`       | 500             | Buffer alert threshold in MB; must be 100–1048576                                                                                                       |
| `cloud_quota_percent` | 90              | When a cloud account is ≥ this % full, its oldest uploaded file is deleted from the cloud before each new upload (1 delete per 1 upload); must be 1–100 |
| `verify_uploads`      | true            | Verify checksum after upload                                                                                                                            |
| `log_level`           | info            | debug/info/warn/error                                                                                                                                   |

### Account Settings

| Key           | Required | Description                  |
| ------------- | -------- | ---------------------------- |
| `type`        | Yes      | any rclone backend type      |
| `remote_name` | Yes      | Name from `rclone config`    |
| `path`        | Yes      | Remote subdirectory          |
| `bwlimit`     | No       | e.g. "10M" for 10 MB/s limit |

### Camera Settings

| Key                  | Required | Description                                                                                                                       |
| -------------------- | -------- | --------------------------------------------------------------------------------------------------------------------------------- |
| `id`                 | Yes      | Unique identifier                                                                                                                 |
| `name`               | Yes      | Human-readable name                                                                                                               |
| `rtsp_url`           | Yes      | Full RTSP URL with auth; use a `{token}` placeholder here when `token_refresh` is enabled                                         |
| `stream`             | No       | `main` (default) or `sub` — auto-swaps common main/sub path conventions (`subtype=0/1`, `Channels/101/102`); or use `{stream}` placeholder in URL |
| `audio`              | No       | `true` (default) — audio re-encoded to AAC (cameras often send pcm_alaw/G.711 which MP4 can't mux); `false` = video-only          |
| `account`            | Yes      | Key from accounts section                                                                                                         |
| `ffmpeg_input_opts`  | No       | Input flags (tcp, timeout)                                                                                                        |
| `start_delay`        | No       | Seconds to wait after a new stream URL before starting FFmpeg (cloud cameras: 10-15). Default 0                                   |
| `video_timeout`      | No       | Restart FFmpeg if no video frame is written for this many seconds (0 = off). Default 45                                           |
| `session_max_seconds` | No      | Cloud cameras: request a fresh stream session and switch to it after this many seconds, before the relay cuts the video (30-3600, 0 = off, recommended 150). Needs `token_refresh` |
| `ffmpeg_output_opts` | No       | Output flags (codec, format)                                                                                                      |
| `segment_pattern`    | No       | strftime filename pattern                                                                                                         |
| `enabled`            | No       | Enable/disable camera                                                                                                             |

## Token Refresh for Auth-Based RTSP Links

Some cameras only stream through the vendor cloud and hand out an **ephemeral, single-consumer RTSPS URL** (`rtsps://example.com/live/<id>?token=...`). Sentinel can refresh those tokens automatically — for any RTSP/RTSPS link that needs a token or auth:

1. In the camera's `rtsp_url`, put **`{token}`** where the token goes:
   `rtsp_url: "rtsps://example.com:443/live/<device_id>?token={token}"`
2. Add a top-level `token_refresh` section with 4 keys:

| Key                | Type   | Description                                                                                                            |
| ------------------ | ------ | ---------------------------------------------------------------------------------------------------------------------- |
| `enabled`          | bool   | Master switch — is refresh needed? `true`/`false`                                                                      |
| `interval_minutes` | int    | Re-run the command this often, in minutes (≥ 1)                                                                        |
| `camera_ids`       | list   | Ids of **all** cameras that need the token refreshed, e.g. `["cam1","cam2"]`                                         |
| `command`          | string | Command that prints the new token (or a full `rtsp(s)://` URL) on stdout; `{camera_id}` is replaced with the camera id |

```yaml
token_refresh:
    enabled: true
    interval_minutes: 30
    camera_ids: ["cam1"]
    command: "/opt/sentinel/scripts/refresh_token.example.sh {camera_id}"
```

Command contract: run via `/bin/sh -c` (Linux only), must exit 0, 60s timeout. Banner/usage lines in stdout are fine: the **first stdout line that is an `rtsp://`/`rtsps://` URL on its own** is the new stream URL (this matches a vendor CLI's `stream` command, which prints the URL on its own line and repeats it inside example commands). If there is none and the camera's `rtsp_url` contains `{token}`, the last stdout line is used as the token. Anything else is rejected and the previous URL stays in use. See [scripts/refresh_token.example.sh](scripts/refresh_token.example.sh) for a ready-to-adapt example (one `case` branch per camera id).

Behavior:

- The refresh worker runs **once at startup**, then every `interval_minutes`, for each camera in `camera_ids`.
- The refreshed URL is kept **in memory only** (nothing is written to disk; `config.yaml` is never rewritten). After a restart the URL is generated again by the startup refresh, and the camera starts recording as soon as it is available.
- The capture loop re-resolves `rtsp_url` before every ffmpeg start, so a refreshed link is used for the next recording start; while a `{token}` camera has no link yet, ffmpeg is not started (it waits for the first refresh).
- Credentials/tokens are masked in logs (`user:***@`, `token=***`).
- ffmpeg handles `rtsps://` natively; keep `-rtsp_transport tcp` in `ffmpeg_input_opts` (the cloud relay requires TCP). The server needs outbound 443 to the vendor cloud host.
- Cloud RTSPS sessions are single-consumer: don't open the same stream in another player while sentinel records.
- Validation: `enabled: true` requires `command`, non-empty `camera_ids`, `interval_minutes >= 1`, and all `camera_ids` must exist in `cameras:` — otherwise startup fails with a clear error.

## Plugins

Sentinel can pipe each camera's **live stream** into your own script or service, in parallel with the normal record → buffer → upload pipeline. Declare a top-level `plugins:` list in `config.yaml`; for every enabled plugin × enabled camera, Sentinel runs a **separate ffmpeg** that outputs MPEG-TS to stdout and pipes it into the plugin's **stdin**:

```yaml
plugins:
  - name: "motion_alert"                                          # label used in logs
    command: "/opt/sentinel/scripts/motion_alert.sh {camera_id}"  # run via /bin/sh -c; stdin = the stream
    streams: "both"                                               # tracks to feed: video | audio | both (default both)
    enabled: true                                                 # false = skip this plugin (default true)
    restart_delay: 5                                              # seconds before restarting after plugin/stream ends (default 5)
```

| Key             | Required             | Description                                                                                            |
| --------------- | -------------------- | ------------------------------------------------------------------------------------------------------ |
| `name`          | No                   | Label in logs; defaults to `plugin0`, `plugin1`, …                                                     |
| `command`       | Yes (when `enabled`) | Shell command run via `/bin/sh -c`; `{camera_id}` is replaced with the camera id; its **stdin is the stream** |
| `streams`       | No                   | `video`, `audio` or `both` (default) — which tracks are fed                                            |
| `enabled`       | No                   | `true` (default) / `false`                                                                             |
| `restart_delay` | No                   | Seconds to wait before restarting after the plugin or stream ends; must be ≥ 0 (default 5)            |

Behavior:

- The stream on stdin is **MPEG-TS** (video stream-copied, audio re-encoded to AAC). Decode it inside the plugin, e.g. `ffmpeg -i pipe:0 ...`, or parse the TS directly.
- The plugin process also receives the env vars `SENTINEL_CAMERA_ID` and `SENTINEL_PLUGIN_NAME`.
- Plugin **stdout → info log, stderr → warning log**; URLs in the output are redacted (credentials/tokens masked), as everywhere else.
- If the camera's `rtsp_url` contains `{token}`, the feeder waits for the first `token_refresh` (like the recorder does) and follows refreshed URLs on each restart.
- When ffmpeg ends, the plugin gets a short grace period (10 s) to drain its stdin before being stopped; when the plugin exits first, its ffmpeg is stopped. Either way both are restarted after `restart_delay`.
- Validation: `streams` must be `video`/`audio`/`both`; `enabled: true` requires `command`; `restart_delay` must be ≥ 0 — otherwise startup fails with a clear error.
- Note for single-consumer cloud RTSPS links: every plugin opens its **own** connection to the camera, on top of the recorder — check that the vendor allows multiple concurrent consumers.

Example plugin (saves one snapshot per minute from the live stream):

```bash
#!/bin/sh
# /opt/sentinel/scripts/snapshot.sh — receives the camera stream on stdin
ffmpeg -hide_banner -loglevel error -i pipe:0 -vf fps=1/60 -q:v 5 "/opt/sentinel/data/snaps/$1-%Y%m%d_%H%M%S.jpg"
```

## Storage Estimates

| Stream             | Bitrate   | 24h per cam | 4 cams × 24h |
| ------------------ | --------- | ----------- | ------------ |
| 1080p Main (H.265) | ~3 Mbps   | 32 GB       | 128 GB       |
| 720p Sub (H.265)   | ~1 Mbps   | 11 GB       | 44 GB        |
| D1 Sub (H.265)     | ~0.5 Mbps | 5.5 GB      | 22 GB        |

**Free tier coverage (4 free-tier cloud accounts = 60 GB):**

- 1080p Main: ~11 hours
- 720p Sub: ~33 hours ✓
- D1 Sub: ~66 hours ✓

**Recommendation**: Use sub-stream (720p/D1) for 24h coverage on free tiers, or pay for a larger storage plan.

## Theft Resistance Details

| Threat            | Mitigation                                            |
| ----------------- | ----------------------------------------------------- |
| Power cut         | segments of `segment_duration` s → max that much loss |
| WiFi cut          | Wired ethernet preferred; 4G USB modem failover       |
| NVR stolen        | No local recording needed; Pi hidden separately       |
| Camera smashed    | Other cameras still upload                            |
| rclone rate limit | Per-account sequential uploads + bwlimit              |

## Segment Tracking (SQLite)

The app keeps a single SQLite database, `sentinel_db` (next to the buffer dir, e.g. `/opt/sentinel/data/sentinel_db`), with **one table per enabled camera** (table name = camera id). Every buffer file is one row:

| Column                       | Meaning                                            |
| ---------------------------- | -------------------------------------------------- |
| `filename`                   | Segment file name (unique per camera)              |
| `path`                       | Absolute local path                                |
| `account_key`                | Upload account used                                |
| `size_bytes`                 | Size at creation                                   |
| `status`                     | `LOCAL` (on disk only) → `CLOUD` (upload verified) |
| `attempts` / `last_error`    | Upload retry tracking                              |
| `created_at` / `uploaded_at` | Unix timestamps                                    |

Lifecycle:

- Segment file created → row inserted with `status=LOCAL`
- Upload verified (`--checksum` + remote `lsf`) → `status=CLOUD`, local file deleted immediately
- App restart → a background thread scans the buffer dirs, reconciles with the DB and re-queues all `LOCAL` rows; files already `CLOUD` get their leftover local copy deleted; rows for missing local files are kept — a row lives as long as the clip exists locally OR in the cloud
- Quota cleanup (account ≥ `cloud_quota_percent` full): the oldest cloud file is deleted before each upload → its DB row is deleted too

Inspect:

```bash
sqlite3 /opt/sentinel/data/sentinel_db "SELECT filename,status,attempts,last_error FROM cam1 ORDER BY id DESC LIMIT 20"
sqlite3 /opt/sentinel/data/sentinel_db ".tables"   # one table per enabled camera
```

## Monitoring

### Health Endpoint

```json
{
	"status": "healthy",
	"timestamp": 1699999999,
	"cameras": {
		"cam1": {
			"enabled": true,
			"last_heartbeat": 1699999995,
			"segments_uploaded": 2847,
			"segments_failed": 0,
			"pending_uploads": 1
		}
	}
}
```

### Prometheus Metrics

```
sentinel_segments_uploaded_total{camera="cam1"} 2847
sentinel_segments_failed_total{camera="cam1"} 0
sentinel_pending_uploads{camera="cam1"} 1
sentinel_bytes_uploaded_total{camera="cam1"} 9483274112
sentinel_last_heartbeat{camera="cam1"} 1699999995
```

## Troubleshooting

### FFmpeg reconnects constantly

- Check RTSP URL works: `ffplay -rtsp_transport tcp "rtsp://..."`
- Increase timeout: `-timeout 20000000` (20s, microseconds)
- Use camera's sub-stream for lower bandwidth

### Uploads failing

- Test rclone: `rclone lsf cam1_cloud:sentinel/cam1`
- Check quota: `rclone about cam1_cloud:`
- Verify service account permissions
- `read-only file system ... rclone.conf` in the logs → the systemd unit must allow writing the rclone config dir: `ReadWritePaths=... %h/.config/rclone` (already in the shipped unit). Re-run install.sh / daemon-reload if an old unit is installed. The app also self-heals: when rclone.conf is read-only it copies it (mode 600) to a writable file next to `sentinel_db` (or `/tmp`) and points RCLONE_CONFIG at the copy
- `network is unreachable` to the cloud provider's API over IPv6 → the host has no IPv6 route; check `ip route`, `ip -6 route`, and disable IPv6 if unused: `sysctl -w net.ipv6.conf.all.disable_ipv6=1` (persist in /etc/sysctl.d/)
- `No route to host` to the DVR → the host has no route to the camera subnet; `ip route get <dvr-ip>`, fix interface/route or VPN AllowedIPs

### Buffer filling up

- Upload slower than capture → reduce bitrate or increase `bwlimit`
- Check network: `iperf3` to test upstream
- Monitor: `curl localhost:9871/metrics`

## License

MIT License - see LICENSE file
