# syntax=docker/dockerfile:1
FROM golang:1.27.3-alpine@sha256:fa3d596898d9f126af7c01d14ee7597bab3f39cccf392ef36b69fe77cd681f18 AS builder
ARG SOURCE_COMMIT=4f00299f1130835ab81969dd953ed6d26906c675
RUN apk add --no-cache git ca-certificates nodejs npm
WORKDIR /src
RUN git init . \
    && git remote add origin https://github.com/VictoriaMetrics/mcp-victoriametrics.git \
    && git fetch --depth 1 origin "${SOURCE_COMMIT}" \
    && git checkout --detach FETCH_HEAD
RUN cd web && npm ci && npm run build
RUN go mod download && CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/mcp-victoriametrics ./cmd/mcp-victoriametrics

FROM alpine:3.24@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf
ARG BASHIO_VERSION=0.17.5
RUN apk add --no-cache bash ca-certificates tini curl jq \
    && mkdir -p /usr/lib/bashio \
    && curl -L -f -s "https://github.com/hassio-addons/bashio/archive/v${BASHIO_VERSION}.tar.gz" \
    | tar -xzf - --strip 1 -C /usr/lib/bashio \
    && ln -s /usr/lib/bashio/lib/bashio /usr/bin/bashio
COPY --from=builder /out/mcp-victoriametrics /usr/local/bin/mcp-victoriametrics
COPY rootfs /
EXPOSE 18081
ENTRYPOINT ["/sbin/tini", "--", "/entrypoint.sh"]
LABEL org.opencontainers.image.source="https://github.com/JaneJeon/homeassistant-apps"
