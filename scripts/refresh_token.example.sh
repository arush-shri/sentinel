#!/bin/sh
# Example token-refresh command for Sentinel's token_refresh.command.
#
# Sentinel runs:  /bin/sh -c "<command>"  with {camera_id} replaced by the camera id,
# once at startup and then every token_refresh.interval_minutes, for each camera
# listed in token_refresh.camera_ids.
#
# Contract:
#   - $1 = camera id (because the config command ends with {camera_id})
#   - print the NEW token on stdout if that camera's rtsp_url contains {token},
#     OR print the full new rtsp(s):// URL if it does not
#   - the last non-empty stdout line is used; exit code must be 0 on success
#   - a 60s timeout applies; on failure Sentinel keeps the previous URL and retries
#     on the next interval
#
# Vendor CLI example (pip install your camera vendor's CLI, then run it once on
# this server to create its session file, e.g.:
#   python3 -m vendor_camera_cli login --email you@example.com):
case "$1" in
  cam1)
    python3 -m vendor_camera_cli stream --device-id <CAMERA_UUID_1> --quality high
    ;;
  cam2)
    python3 -m vendor_camera_cli stream --device-id <CAMERA_UUID_2> --quality high
    ;;
  *)
    echo "refresh_token.example.sh: unknown camera id '$1'" >&2
    exit 1
    ;;
esac
