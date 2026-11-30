FROM python:3.11-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    CONNECTOR_STATE_FILE=/data/gmail-connections.json

COPY pyproject.toml README.md ./
COPY src/ ./src/
COPY connectors/ ./connectors/

RUN pip install --no-cache-dir .

# Create directory for mounted connector plugins
RUN mkdir -p /data && chmod 700 /data

EXPOSE 8080

CMD ["stovo-connector", "host", "--dir", "./connectors", "--host", "0.0.0.0", "--port", "8080", "--state-file", "/data/gmail-connections.json"]
