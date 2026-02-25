FROM python:3.12-slim

# Install FFmpeg + ffprobe
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python deps
COPY src/worker/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy worker code
COPY src/worker/ .

# Create temp directory
RUN mkdir -p /tmp/agent22

# Health check (worker writes a heartbeat file)
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import os, time; assert time.time() - os.path.getmtime('/tmp/agent22/.heartbeat') < 60" || exit 1

ENV PYTHONUNBUFFERED=1

CMD ["python", "pipeline.py"]
