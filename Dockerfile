FROM rust:1.89-trixie AS builder
WORKDIR /workspace
COPY stovo-connector-sdk/ stovo-connector-sdk/
COPY stovo-public-connectors/ stovo-public-connectors/
WORKDIR /workspace/stovo-public-connectors
RUN cargo build --release --locked

FROM debian:trixie-slim
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates wget \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /data && chmod 700 /data
COPY --from=builder /workspace/stovo-public-connectors/target/release/stovo-public-connectors /usr/local/bin/stovo-connector-host
ENV CONNECTOR_HOST=0.0.0.0 CONNECTOR_PORT=8080 CONNECTOR_STATE_FILE=/data/gmail-connections.json
EXPOSE 8080
CMD ["stovo-connector-host"]
