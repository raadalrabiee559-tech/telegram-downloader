FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080 \
    WHISPER_MODEL_PATH=/opt/models/faster-whisper-base \
    ARGOS_PACKAGES_DIR=/opt/argos/packages \
    XDG_DATA_HOME=/opt/argos/data

# ffmpeg for media merging/splitting + nodejs for modern yt-dlp YouTube JS challenges
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        nodejs \
        fonts-noto-core \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Download the speech model and English-to-Arabic translation package at build time.
# The running bot performs inference locally and does not fetch models at runtime.
RUN mkdir -p "$WHISPER_MODEL_PATH" "$ARGOS_PACKAGES_DIR" "$XDG_DATA_HOME" \
    && python - <<'PY'
from huggingface_hub import snapshot_download
from argostranslate import package, translate

snapshot_download(
    repo_id="Systran/faster-whisper-base",
    local_dir="/opt/models/faster-whisper-base",
)
package.update_package_index()
en_ar = next(
    (item for item in package.get_available_packages() if item.from_code == "en" and item.to_code == "ar"),
    None,
)
if en_ar is None:
    raise RuntimeError("Argos English-to-Arabic package was not found")
package.install_from_path(en_ar.download())
smoke = translate.translate("Hello, how are you?", "en", "ar")
if not smoke:
    raise RuntimeError("Argos local translation smoke test returned empty output")
print("Local speech and translation models are ready")
PY

COPY bot.py .

# Run as non-root user for container security
RUN useradd -m -u 1000 botuser \
    && mkdir -p /app/downloads \
    && chown -R botuser:botuser /app \
    && chown -R botuser:botuser /opt/argos /opt/models \
    && fc-cache -f

USER botuser

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", 8080)}', timeout=4)" || exit 1

CMD ["python", "bot.py"]
