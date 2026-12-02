#!/bin/bash
# Cloud DVR Backup - Installer
# Run as root: sudo ./scripts/install.sh

set -euo pipefail

INSTALL_DIR="/opt/cctv-backup"
CONFIG_DIR="/etc/cctv-backup"
BUFFER_DIR="$INSTALL_DIR/data/buffer"
LOG_DIR="/var/log/cctv-backup"
USER="cctv"
GROUP="cctv"

echo "=== Cloud DVR Backup Installer ==="

# Check root
if [[ $EUID -ne 0 ]]; then
   echo "This script must be run as root (use sudo)"
   exit 1
fi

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
        apt-get install -y python3 python3-venv python3-pip ffmpeg rclone
        ;;
    fedora|centos|rhel|rocky|almalinux)
        dnf install -y python3 python3-venv python3-pip ffmpeg rclone
        ;;
    arch|manjaro)
        pacman -Sy --noconfirm python python-virtualenv ffmpeg rclone
        ;;
    *)
        echo "Unsupported OS: $OS. Please install manually: python3, ffmpeg, rclone"
        exit 1
        ;;
esac

# Create user
if ! id "$USER" &>/dev/null; then
    echo "Creating user: $USER"
    useradd --system --shell /usr/sbin/nologin --home-dir "$INSTALL_DIR" --groups video "$USER"
fi

# Create directories
echo "Creating directories..."
mkdir -p "$INSTALL_DIR" "$CONFIG_DIR" "$BUFFER_DIR" "$LOG_DIR"
chown -R "$USER:$GROUP" "$INSTALL_DIR" "$BUFFER_DIR" "$LOG_DIR"
chmod 750 "$BUFFER_DIR" "$LOG_DIR"

# Copy project files
echo "Copying project files..."
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cp -r "$SCRIPT_DIR"/src "$INSTALL_DIR/"
cp -r "$SCRIPT_DIR"/config "$INSTALL_DIR/"
cp "$SCRIPT_DIR"/requirements.txt "$INSTALL_DIR/"
cp "$SCRIPT_DIR"/README.md "$INSTALL_DIR/" 2>/dev/null || true

# Python virtual environment
echo "Setting up Python venv..."
cd "$INSTALL_DIR"
sudo -u "$USER" python3 -m venv venv
sudo -u "$USER" venv/bin/pip install --upgrade pip
sudo -u "$USER" venv/bin/pip install -r requirements.txt

# Config file
if [[ ! -f "$CONFIG_DIR/config.yaml" ]]; then
    echo "Installing config template..."
    cp "$INSTALL_DIR/config/config.example.yaml" "$CONFIG_DIR/config.yaml"
    chown "$USER:$GROUP" "$CONFIG_DIR/config.yaml"
    chmod 640 "$CONFIG_DIR/config.yaml"
    echo ">>> EDIT $CONFIG_DIR/config.yaml with your camera RTSP URLs and rclone remotes <<<"
else
    echo "Config already exists at $CONFIG_DIR/config.yaml"
fi

# Symlink config for convenience
ln -sf "$CONFIG_DIR/config.yaml" "$INSTALL_DIR/config/config.yaml"

# Systemd service
echo "Installing systemd service..."
cp "$SCRIPT_DIR/systemd/cctv-backup.service" /etc/systemd/system/
systemctl daemon-reload

# rclone config hint
echo ""
echo "=== Next Steps ==="
echo "1. Configure rclone for each Google account:"
echo "   sudo -u $USER rclone config"
echo "   Create remotes named: gdrive_cam1, gdrive_cam2, etc."
echo ""
echo "2. Edit config:"
echo "   nano $CONFIG_DIR/config.yaml"
echo ""
echo "3. Test rclone:"
echo "   sudo -u $USER $INSTALL_DIR/venv/bin/python -m src.cctv_backup -c $CONFIG_DIR/config.yaml --test-rclone"
echo ""
echo "4. Start service:"
echo "   systemctl enable --now cctv-backup"
echo ""
echo "5. Check status:"
echo "   systemctl status cctv-backup"
echo "   journalctl -u cctv-backup -f"
echo ""
echo "6. Health check:"
echo "   curl http://localhost:9871/health"
echo "   curl http://localhost:9871/metrics"