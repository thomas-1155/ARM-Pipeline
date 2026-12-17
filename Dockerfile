FROM python:3.12-slim

# ffmpeg for playback + Intel VAAPI driver (non-free has the H.264 encoder for UHD 730/770);
# tesseract reads DVD/Blu-ray picture subtitles so the episode check can read instead of listen
RUN set -eux; \
    if [ -f /etc/apt/sources.list.d/debian.sources ]; then \
      sed -i 's/^Components: main$/Components: main contrib non-free non-free-firmware/' /etc/apt/sources.list.d/debian.sources; \
    fi; \
    apt-get update; \
    apt-get install -y --no-install-recommends ffmpeg intel-media-va-driver-non-free vainfo procps tesseract-ocr tesseract-ocr-eng; \
    rm -rf /var/lib/apt/lists/*

# speech-to-text for the episode check (CPU, int8); the model itself downloads on first use to /mnt/scratch
RUN pip install --no-cache-dir "faster-whisper>=1.1,<2"

WORKDIR /app
COPY app/ /app/
COPY Dockerfile /image.Dockerfile
ENV PYTHONUNBUFFERED=1 LIBVA_DRIVER_NAME=iHD
EXPOSE 8090
CMD ["python3", "/app/server.py"]
