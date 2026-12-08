#!/bin/bash
# Sentinel - Installer
# Run as your normal user with sudo: sudo ./scripts/install.sh
#
# The service runs as YOU (SUDO_USER), so rclone uses your existing
# ~/.config/rclone/rclone.conf directly — nothing is copied.
# The application config is NOT installed — you create it yourself.

set -euo pipefail

INSTALL_DIR="/opt/sentinel"
CONFIG_DIR="/etc/sentinel"
BUFFER_DIR="$INSTALL_DIR/data/buffer"
LOG_DIR="/var/log/sentinel"

echo "=== Sentinel Installer ==="

# Check root
if [[ $EUID -ne 0 ]]; then
   echo "This script must be run as root (use sudo)"
   exit 1
fi

# Service runs as the invoking user so it can use that user's rclone config
if [[ -n "${SUDO_USER:-}" ]]; then
    SVC_USER="$SUDO_USER"
else
    SVC_USER="sentinel"
    if ! id "$SVC_USER" &>/dev/null; then
        echo "Creating system user: $SVC_USER"
        useradd --system --shell /usr/sbin/nologin --home-dir /home/"$SVC_USER" --groups video "$SVC_USER" 2>/dev/null || \
        useradd --system --shell /usr/sbin/nologin --groups video "$SVC_USER"
    fi
fi
SVC_GROUP="$(id -gn "$SVC_USER")"
echo "Service will run as: $SVC_USER ($SVC_GROUP)"

# Detect OS
if [[ -f /etc/os-release ]]; then
    . /etc/os-release
    OS=$ID
else
    echo "Cannot detect OS"
    exit 1
fi

echo "Detected OS: $OS"

# Install dependencies
echo "Installing system dependencies..."
case $OS in
    ubuntu|debian|raspbian)
        apt-get update
        # libsqlite3-0: the app keeps its segment DB (sentinel_db) in SQLite via python's sqlite3 module
        apt-get install -y python3 python3-venv python3-pip ffmpeg rclone libsqlite3-0
        ;;
    fedora|centos|rhel|rocky|almalinux)
        dnf install -y python3 python3-venv python3-pip ffmpeg rclone sqlite
        ;;
    arch|manjaro)
        pacman -Sy --noconfirm python python-virtualenv ffmpeg rclone sqlite
        ;;
    *)
        echo "Unsupported OS: $OS. Please install manually: python3 (3.9+, with sqlite3 module), ffmpeg, rclone, sqlite libs"
        exit 1
        ;;
esac

# Create directories
echo "Creating directories..."
mkdir -p "$INSTALL_DIR" "$CONFIG_DIR" "$BUFFER_DIR" "$LOG_DIR"
chown -R "$SVC_USER:$SVC_GROUP" "$INSTALL_DIR" "$CONFIG_DIR" "$BUFFER_DIR" "$LOG_DIR"
# 750 on CONFIG_DIR: the service user must be able to traverse /etc/sentinel
# to read config.yaml — under a sudo umask of 077 the mkdir above yields 700 root:root.
chmod 750 "$CONFIG_DIR" "$BUFFER_DIR" "$LOG_DIR"

# Copy project files (code + example config only — NEVER the source repo's real
# config.yaml, which may hold RTSP credentials). The old installed config dir is
# removed first: its config.yaml is a symlink from a previous install, and cp
# refuses to write through a dangling symlink ("not writing through dangling
# symlink"), which would abort the install under set -e.
echo "Copying project files..."
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
rm -rf "$INSTALL_DIR/src" "$INSTALL_DIR/config"
cp -r "$SCRIPT_DIR"/src "$INSTALL_DIR/"
mkdir -p "$INSTALL_DIR/config"
cp "$SCRIPT_DIR"/config/config.example.yaml "$INSTALL_DIR/config/"
cp "$SCRIPT_DIR"/requirements.txt "$INSTALL_DIR/"
cp "$SCRIPT_DIR"/README.md "$INSTALL_DIR/" 2>/dev/null || true

# Python virtual environment (as the service user)
echo "Setting up Python venv..."
cd "$INSTALL_DIR"
sudo -u "$SVC_USER" python3 -m venv venv
sudo -u "$SVC_USER" venv/bin/pip install --upgrade pip
sudo -u "$SVC_USER" venv/bin/pip install -r requirements.txt

# Verify the venv python can actually use sqlite3 (app auto-creates sentinel_db with it)
echo "Checking python3 + sqlite3 in venv..."
if ! sudo -u "$SVC_USER" venv/bin/python -c "import sys, sqlite3; assert sys.version_info >= (3, 9), sys.version" 2>/dev/null; then
    echo "ERROR: venv python is missing sqlite3 or is older than Python 3.9."
    case $OS in
        ubuntu|debian|raspbian)        echo "  Fix: sudo apt-get install -y python3-venv python3-full libsqlite3-0" ;;
        fedora|centos|rhel|rocky|almalinux) echo "  Fix: sudo dnf install -y python3 sqlite" ;;
        arch|manjaro)                  echo "  Fix: sudo pacman -S python sqlite" ;;
    esac
    exit 1
fi
echo "  python3 + sqlite3 OK"

# Verify the single supported application entry point from the installed layout.
echo "Verifying application entry point..."
sudo -u "$SVC_USER" "$INSTALL_DIR/venv/bin/python" -m src.main --help >/dev/null
echo "  src.main entry point OK"

# App config: seed $CONFIG_DIR/config.yaml from the project's example config
# if it doesn't exist yet, so the installed project dir has a valid
# config/config.yaml right after install (not a dangling symlink).
# An existing config is preserved — re-running install.sh never clobbers it.
# (A dangling symlink at the target would make cp fail, so remove it first.)
if [[ -L "$CONFIG_DIR/config.yaml" && ! -e "$CONFIG_DIR/config.yaml" ]]; then
    rm -f "$CONFIG_DIR/config.yaml"
fi
if [[ ! -f "$CONFIG_DIR/config.yaml" ]]; then
    cp "$INSTALL_DIR/config/config.example.yaml" "$CONFIG_DIR/config.yaml"
    echo "Seeded $CONFIG_DIR/config.yaml from config.example.yaml — edit it to add your cameras"
fi
# Always enforce ownership/permissions, even for a pre-existing file: one created
# earlier by root (sudo cp under a 077 umask -> root:root 600) is unreadable by the service user.
chown "$SVC_USER:$SVC_GROUP" "$CONFIG_DIR/config.yaml"
chmod 640 "$CONFIG_DIR/config.yaml"
# Symlink so the service's relative -c config/config.yaml works.
ln -sf "$CONFIG_DIR/config.yaml" "$INSTALL_DIR/config/config.yaml"

# Verify the service user can see rclone remotes (uses their real config)
echo "Checking rclone config for $SVC_USER..."
if sudo -u "$SVC_USER" rclone listremotes 2>/dev/null | grep -q .; then
    echo "  rclone remotes found:"
    sudo -u "$SVC_USER" rclone listremotes | sed 's/^/    - /'
else
    echo "  WARNING: no rclone remotes visible to $SVC_USER."
    echo "  Run: rclone config   (as $SVC_USER, create gdrive_cam1, gdrive_cam2, ...)"
fi

# Systemd service — substitute the real user into User=/Group=
echo "Installing systemd service (User=$SVC_USER)..."
sed -e "s/^User=.*/User=$SVC_USER/" -e "s/^Group=.*/Group=$SVC_GROUP/" \
    "$SCRIPT_DIR/systemd/sentinel.service" > /etc/systemd/system/sentinel.service
systemctl daemon-reload

echo ""
echo "=== Next Steps ==="
echo "1. Edit the app config (seeded from config.example.yaml on first install):"
echo "   sudo nano $CONFIG_DIR/config.yaml"
echo "   (add camera RTSP URLs; account remote_names must match: rclone listremotes)"
echo ""
echo "2. Test rclone from the app:"
echo "   sudo -u $SVC_USER $INSTALL_DIR/venv/bin/python -m src.main -c $CONFIG_DIR/config.yaml --test-rclone"
echo ""
echo "3. Start service:"
echo "   systemctl enable --now sentinel"
echo ""
echo "4. Check status:"
echo "   systemctl status sentinel"
echo "   journalctl -u sentinel -f"
echo ""
echo "5. Health check:"
echo "   curl http://localhost:9871/health"
echo "   curl http://localhost:9871/metrics"