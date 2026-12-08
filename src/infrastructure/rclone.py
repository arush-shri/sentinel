import os
try:
    import pwd
except ImportError:  # Windows has no pwd module; use HOME-based config candidates.
    pwd = None
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional
import yaml

def rclone_env(writable_dir: Optional[str] = None) -> dict:
    """Return environment for rclone subprocesses with RCLONE_CONFIG resolved.

    Candidate configs (in order): preset RCLONE_CONFIG, passwd home of the
    running uid (not $HOME, which sudo/systemd may leave pointing at /root),
    SUDO_USER's home, then $HOME. A candidate must exist and be readable by
    the current uid — otherwise rclone fails with "permission denied".

    rclone also needs WRITE access to rclone.conf: it saves refreshed OAuth
    tokens there and fails with "Failed to save config ... read-only file
    system" when the file is read-only (e.g. systemd ProtectSystem=strict with
    an old unit lacking ReadWritePaths for the rclone config dir). So a
    candidate is used in place only when writable; a readable-but-not-writable
    config is copied (mode 600) to the first writable location among
    [writable_dir, system temp dir] and RCLONE_CONFIG points at the copy.
    """
    env = os.environ.copy()
    preset = env.get("RCLONE_CONFIG")
    candidates = []
    if preset:
        candidates.append(preset)
    if pwd is not None and hasattr(os, "getuid"):
        candidates.append(os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".config", "rclone", "rclone.conf"))
    sudo_user = env.get("SUDO_USER")
    if sudo_user:
        candidates.append(f"/home/{sudo_user}/.config/rclone/rclone.conf")
    candidates.append(os.path.expanduser("~/.config/rclone/rclone.conf"))

    readable = None
    for c in candidates:
        if os.path.isfile(c) and os.access(c, os.R_OK):
            if os.access(c, os.W_OK):
                env["RCLONE_CONFIG"] = c
                return env  # readable AND writable — use in place
            if readable is None:
                readable = c  # remember for the copy fallback below
    if readable is None:
        if preset:
            print(f"WARNING: RCLONE_CONFIG={preset} is not readable by uid {os.getuid()} — resolving rclone.conf instead",
                  file=sys.stderr)
            env.pop("RCLONE_CONFIG")  # don't let rclone chase an unreadable path
        return env

    if preset and readable != preset:
        print(f"WARNING: RCLONE_CONFIG={preset} is not readable by uid {os.getuid()} — using {readable} instead",
              file=sys.stderr)
    # Readable but not writable: copy to a writable location so rclone can
    # persist refreshed OAuth tokens (otherwise every call fails, read-only fs)
    targets = [Path(writable_dir)] if writable_dir else []
    targets.append(Path(tempfile.gettempdir()))  # PrivateTmp=yes keeps /tmp writable
    for target_dir in targets:
        copy_path = target_dir / "rclone.conf"
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(readable, copy_path)
            os.chmod(copy_path, 0o600)
            env["RCLONE_CONFIG"] = str(copy_path)
            print(f"NOTE: {readable} is not writable by uid {os.getuid()} — using writable copy "
                  f"{copy_path} so rclone can save refreshed tokens", file=sys.stderr)
            return env
        except OSError:
            continue
    print(f"WARNING: no writable location for a rclone.conf copy — using {readable} as-is", file=sys.stderr)
    env["RCLONE_CONFIG"] = readable
    return env

def ensure_remote_dir(remote: str, path: str) -> bool:
    """Ensure remote directory exists; create it if missing. Returns True if accessible."""
    env = rclone_env()
    target = f"{remote}:{path}" if path else f"{remote}:"
    result = subprocess.run(
        ["rclone", "lsf", target],
        capture_output=True, text=True, timeout=30, env=env
    )
    if result.returncode == 0:
        return True
    # Directory may not exist yet — try to create it
    if "directory not found" in result.stderr.lower() or "not found" in result.stderr.lower():
        mkdir_result = subprocess.run(
            ["rclone", "mkdir", target],
            capture_output=True, text=True, timeout=30, env=env
        )
        if mkdir_result.returncode == 0:
            # Verify it's now listable
            verify = subprocess.run(
                ["rclone", "lsf", target],
                capture_output=True, text=True, timeout=30, env=env
            )
            return verify.returncode == 0
    return False

def test_rclone(config_path: Path):
    """Test all configured rclone remotes, auto-creating missing directories"""
    with open(config_path) as f:
        raw = yaml.safe_load(f)

    env = rclone_env()
    print("Testing rclone remotes...")
    all_ok = True
    for key, acc in raw.get("accounts", {}).items():
        remote = acc.get("remote_name")
        path = acc.get("path", "")
        print(f"\n  Testing {key} -> {remote}:{path}")
        try:
            result = subprocess.run(
                ["rclone", "lsf", f"{remote}:{path}"],
                capture_output=True, text=True, timeout=30, env=env
            )
            if result.returncode == 0:
                count = len(result.stdout.strip().split()) if result.stdout.strip() else 0
                print(f"    OK - {count} items")
            elif "directory not found" in result.stderr.lower() or "not found" in result.stderr.lower():
                print(f"    Directory missing, creating: {remote}:{path}")
                if ensure_remote_dir(remote, path):
                    print(f"    OK - created and verified")
                else:
                    print(f"    FAILED - could not create directory")
                    all_ok = False
            else:
                print(f"    FAILED: {result.stderr.strip()[-500:]}")
                all_ok = False
        except subprocess.TimeoutExpired:
            print("    TIMEOUT")
            all_ok = False
        except Exception as e:
            print(f"    ERROR: {e}")
            all_ok = False

    print(f"\n{'All remotes OK' if all_ok else 'Some remotes FAILED'}")
    return all_ok
