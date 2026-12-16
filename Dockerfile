ARG PYTHON_BASE_IMAGE=python:3.12-alpine@sha256:6d43704baacd1bfbe7c295d7f13079d5d8104ed33568873133f8fc69980419df
FROM ${PYTHON_BASE_IMAGE}

ARG IMAGE_CREATED
ARG IMAGE_REVISION
ARG IMAGE_VERSION
ARG IMAGE_SOURCE=https://github.com/Monsterray/mochad-mqtt-bridge

LABEL org.opencontainers.image.title="mochad-mqtt-bridge"
LABEL org.opencontainers.image.description="MQTT bridge for a running mochad X10 TCP service"
LABEL org.opencontainers.image.version="${IMAGE_VERSION}"
LABEL org.opencontainers.image.created="${IMAGE_CREATED}"
LABEL org.opencontainers.image.revision="${IMAGE_REVISION}"
LABEL org.opencontainers.image.vendor="MQTT Mochad Bridge contributors"
LABEL org.opencontainers.image.source="${IMAGE_SOURCE}"
LABEL org.opencontainers.image.documentation="${IMAGE_SOURCE}"
LABEL org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

RUN apk add --no-cache \
    su-exec \
    tini \
    tzdata \
    && mkdir -p /usr/share/mochad-mqtt-bridge \
    && mkdir -p /usr/share/licenses/mochad-mqtt-bridge \
    && apk info > /usr/share/mochad-mqtt-bridge/apk-info.txt \
    && mkdir -p /config

COPY requirements.txt requirements.release.txt ./
RUN pip install --no-cache-dir --no-compile --require-hashes -r requirements.release.txt

COPY LICENSE.md /usr/share/licenses/mochad-mqtt-bridge/LICENSE.md
COPY . .
RUN chown -R root:root /app \
    && chmod -R go-w /app \
    && rm -f /sbin/apk /usr/bin/wget /bin/wget

ENV PUID=911
ENV PGID=911
ENV TZ=UTC
ENV UMASK=022
ENV MOCHAD_HOST=mochad
ENV MOCHAD_PORT=1099
ENV MQTT_HOST=mosquitto
ENV MQTT_PORT=1883
ENV MQTT_TLS_ENABLED=false
ENV MQTT_BASE_TOPIC=x10
ENV DISCOVERY_CLEANUP=false
ENV DISCOVERY_REGISTRY_PATH=/config/discovery_registry.json
ENV BRIDGE_CONFIG_FILE=/config/bridge.json
ENV ENABLE_MAINTENANCE_BUTTONS=false
ENV BRIDGE_HEALTH_FILE=/config/mqtt-mochad-bridge.health
ENV BRIDGE_HEALTH_MAX_AGE_SECONDS=30
ENV BRIDGE_HEALTH_DISCONNECT_GRACE_SECONDS=120
ENV BRIDGE_HEALTH_REQUIRE_CONNECTED=true
ENV BRIDGE_DEBUG_WIRE=false

VOLUME ["/config"]

COPY docker-entrypoint.sh /app/docker-entrypoint.sh
RUN chown root:root /app/docker-entrypoint.sh \
    && chmod 755 /app/docker-entrypoint.sh

HEALTHCHECK --interval=30s \
            --timeout=5s \
            --start-period=20s \
            --retries=3 \
CMD python /app/healthcheck.py || exit 1

ENTRYPOINT ["/sbin/tini","--","/app/docker-entrypoint.sh"]
CMD ["python", "mqtt_mochad_bridge.py"]
