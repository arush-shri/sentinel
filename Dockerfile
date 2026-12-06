# Sentinel - Docker Image
# Build: docker build -t sentinel .
# Run: docker-compose up -d

FROM python:3.11-slim

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    rclone \
    curl \
    libsqlite3-0 \
    && rm -rf /var/lib/apt/lists/*

# Create non-root user
RUN useradd --system --shell /bin/bash --home-dir /app --groups video sentinel

WORKDIR /app

# Copy project
COPY src/ ./src/
COPY config/ ./config/
COPY requirements.txt .

# Install Python deps
RUN pip install --no-cache-dir -r requirements.txt

# Create directories
RUN mkdir -p /app/data/buffer /var/log/sentinel \
    && chown -R sentinel:sentinel /app/data/buffer /var/log/sentinel /app

USER sentinel

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD curl -f http://localhost:9871/health || exit 1

EXPOSE 9871

ENTRYPOINT ["python", "-m", "src.sentinel", "-c", "config/config.yaml"]