FROM python:3.12-slim
# ffmpeg for merging, nodejs+npm+git for the PO-token provider server
# (YouTube bot-check fix) and as yt-dlp's JavaScript runtime.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg ca-certificates nodejs npm git \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
# PO-token provider server (same version as the pip plugin below)
RUN git clone --depth 1 --branch 2.0.2 \
        https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /opt/bgutil \
    && cd /opt/bgutil/server && npm ci && npx tsc
COPY backend/requirements.txt backend/requirements.txt
RUN pip install --no-cache-dir -r backend/requirements.txt
COPY backend backend
COPY entrypoint.sh entrypoint.sh
RUN chmod +x entrypoint.sh
ENV PORT=8080 MAX_MB=2048
EXPOSE 8080
CMD ["./entrypoint.sh"]
