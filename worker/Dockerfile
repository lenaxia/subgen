# Use the standard python:3.11 image (current Debian stable).
# LEGACY NOTE: this was python:3.11-slim-bullseye "for FFmpeg 6.x /
# PyAV 11.x compatibility" — Bullseye went EOL in Aug 2026 and its apt
# repos 404 (deb.debian.org stopped serving it), breaking every build.
# It is no longer needed: requirements.txt pins av==15.1.0, whose PyPI
# wheels bundle their own FFmpeg libraries, so system libav*-dev is not
# required; the ffmpeg CLI from Debian stable is only used via
# subprocess (probes / segment extraction), where any modern version
# works. Mirrors the CPU image (Dockerfile.system-av, FROM python:3.11).
FROM python:3.11

# Install runtime dependencies in one stage
RUN apt-get update && apt-get install -y \
    ffmpeg \
    curl \
    libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Copy and install Python dependencies
COPY worker/requirements.txt .
RUN pip install --no-cache-dir --timeout=1000 -r requirements.txt

# Copy application code, protobuf files, and shared modules
COPY worker/src/ ./src/
COPY worker/dispatcher_main.py ./
COPY worker/pb/ ./pb/
COPY language_code.py ./

# Set Python path - include pb directory for protobuf imports
ENV PYTHONPATH=/app/src:/app:/app/pb

# Health check using HTTP endpoint
HEALTHCHECK --interval=30s --timeout=10s --retries=3 --start-period=60s \
    CMD curl -f http://localhost:8080/health || exit 1

# Expose gRPC port and HTTP health server port
EXPOSE 50051
EXPOSE 8080

# TODO: Run as non-root user after fixing permissions
# RUN useradd -m -u 1000 worker
# USER worker

# Start the worker
CMD ["python", "-m", "src.main"]
