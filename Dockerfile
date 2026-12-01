# Cloud DVR Backup - Docker Image
# Build: docker build -t cctv-backup .
# Run: docker-compose up -d

FROM python:3.11-slim

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    rclone \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Create non-root user
RUN useradd --system --shell /bin/bash --home-dir /app --groups video cctv

WORKDIR /app

# Copy project
COPY src/ ./src/
COPY config/ ./config/
COPY requirements.txt .

# Install Python deps
RUN pip install --no-cache-dir -r requirements.txt

# Create directories
RUN mkdir -p /var/lib/cctv_buffer /var/log/cctv-backup \
    && chown -R cctv:cctv /var/lib/cctv_buffer /var/log/cctv-backup /app

USER cctv

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD curl -f http://localhost:8080/health || exit 1

EXPOSE 8080

ENTRYPOINT ["python", "-m", "src.cctv_backup", "-c", "config/config.yaml"]