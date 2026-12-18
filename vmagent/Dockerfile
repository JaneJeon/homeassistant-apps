FROM alpine:3.24
ARG TARGETARCH
RUN apk add --no-cache python3 ca-certificates curl
RUN case "$TARGETARCH" in amd64) sha=85aea24a4829cf26033d810aceb7888070bd4eaff321357168ff6db24bf7c00c ;; arm64) sha=8153c4feb73564215950a299c803d5c1e974772cd34b8c162d43ea2c5b516df5 ;; *) exit 1 ;; esac && \
    curl -fsSL "https://github.com/VictoriaMetrics/VictoriaMetrics/releases/download/v1.153.0/vmutils-linux-${TARGETARCH}-v1.153.0.tar.gz" -o /tmp/release.tar.gz && \
    echo "$sha  /tmp/release.tar.gz" | sha256sum -c - && tar -xzf /tmp/release.tar.gz -C / vmagent-prod && rm /tmp/release.tar.gz
COPY --chmod=0755 rootfs/usr/local/bin/start-vmagent /usr/local/bin/start-vmagent
CMD ["/usr/local/bin/start-vmagent"]
LABEL org.opencontainers.image.source="https://github.com/JaneJeon/homeassistant-apps"
