FROM python:3.12-slim

WORKDIR /app
COPY monitor.py /app/monitor.py

ENV PYTHONUNBUFFERED=1 \
    STATE_FILE=/data/state.json \
    TELEGRAM_CHANNEL_ID=@DSSSBUpdates24x7 \
    CHECK_INTERVAL_SECONDS=600

VOLUME ["/data"]

CMD ["python3", "monitor.py", "--loop"]
