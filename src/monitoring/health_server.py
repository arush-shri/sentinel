import json
import time
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse

class HealthHandler(BaseHTTPRequestHandler):
    def __init__(self, *args, app_state=None, **kwargs):
        self.app_state = app_state
        super().__init__(*args, **kwargs)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == self.app_state.config.health.path:
            self.send_health()
        elif parsed.path == self.app_state.config.health.metrics_path:
            self.send_metrics()
        else:
            self.send_response(404)
            self.end_headers()

    def send_health(self):
        cameras_healthy = all(
            s.last_heartbeat > time.time() - 60
            for s in self.app_state.camera_states.values()
            if s.config.enabled
        )
        status = "healthy" if cameras_healthy else "degraded"
        self.send_response(200 if cameras_healthy else 503)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({
            "status": status,
            "timestamp": time.time(),
            "cameras": {
                cid: {
                    "enabled": s.config.enabled,
                    "last_heartbeat": s.last_heartbeat,
                    "segments_uploaded": s.segments_uploaded,
                    "segments_failed": s.segments_failed,
                    "pending_uploads": len(s.segments_pending),
                }
                for cid, s in self.app_state.camera_states.items()
            }
        }).encode())

    def send_metrics(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        lines = [
            "# HELP sentinel_segments_uploaded_total Total segments uploaded",
            "# TYPE sentinel_segments_uploaded_total counter",
        ]
        for cid, s in self.app_state.camera_states.items():
            lines.append(f'sentinel_segments_uploaded_total{{camera="{cid}"}} {s.segments_uploaded}')
            lines.append(f'sentinel_segments_failed_total{{camera="{cid}"}} {s.segments_failed}')
            lines.append(f'sentinel_pending_uploads{{camera="{cid}"}} {len(s.segments_pending)}')
            lines.append(f'sentinel_bytes_uploaded_total{{camera="{cid}"}} {s.total_bytes_uploaded}')
            if s.last_heartbeat:
                lines.append(f'sentinel_last_heartbeat{{camera="{cid}"}} {s.last_heartbeat}')
        self.wfile.write("\n".join(lines).encode())

    def log_message(self, format, *args):
        pass  # Suppress default log
