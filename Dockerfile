FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py watcher.py moodle_session.py ui.html avatar.webp ./

ENV HOME=/tmp \
    MOODLE_MCP_STATE_DIR=/tmp/moodle-state \
    MOODLE_MCP_CACHE_DIR=/tmp/moodle-cache \
    PORT=7860
EXPOSE 7860

CMD ["python", "server.py"]
