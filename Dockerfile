FROM ztd-backend:rc-90a425d
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && git config --global --add safe.directory /home/firza/monitoring-hub-source
COPY apps/api/src /app/src
COPY apps/agent /app/agent
COPY apps/api/scripts /app/scripts
LABEL org.opencontainers.image.revision="194ae6f6296e91bd6a213aea814e1b123ef34fc8"
