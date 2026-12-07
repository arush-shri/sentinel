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
# Qubo example (pip install qubopy, then run once on this server to create
# ~/.qubopy_session.json:  python3 -m qubopy login --email you@example.com):
case "$1" in
  qubo1)
    python3 -m qubopy stream --device-id <CAMERA_UUID_1> --quality high
    ;;
  qubo2)
    python3 -m qubopy stream --device-id <CAMERA_UUID_2> --quality high
    ;;
  *)
    echo "refresh_token.example.sh: unknown camera id '$1'" >&2
    exit 1
    ;;
esac
