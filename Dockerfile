FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    SRTTS_BASE=/app \
    WORK_DIR=/tmp/srtts-work \
    BOT_MODE=webhook

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg poppler-utils ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# engine binary (x86_64 Linux build of gradium-ai/xn-ptts)
RUN mkdir -p /app/bin \
 && curl -sSL -o /tmp/ptts.tar.gz https://github.com/gradium-ai/xn-ptts/releases/download/v0.10.2/ptts-0.10.2-x86_64-unknown-linux-gnu.tar.gz \
 && tar xzf /tmp/ptts.tar.gz -C /tmp \
 && cp /tmp/ptts-0.10.2-x86_64-unknown-linux-gnu/ptts /app/bin/ptts \
 && chmod +x /app/bin/ptts \
 && rm -rf /tmp/ptts.tar.gz /tmp/ptts-0.10.2-x86_64-unknown-linux-gnu

# model files (Arabic + English, q4k) and the four voices
COPY fetch_models.sh /app/fetch_models.sh
RUN bash /app/fetch_models.sh && rm /app/fetch_models.sh

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY bot.py /app/bot.py

EXPOSE 8080
CMD ["python3", "/app/bot.py"]
