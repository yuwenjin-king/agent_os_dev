FROM python:3.11-slim
WORKDIR /srv
RUN apt-get update && apt-get install -y --no-install-recommends postgresql-client \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app app
COPY migrations migrations
RUN mkdir -p /var/lib/agent-monitor /var/lib/agent-backup \
    && chown 65534:65534 /var/lib/agent-monitor /var/lib/agent-backup
USER 65534:65534
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8787"]
