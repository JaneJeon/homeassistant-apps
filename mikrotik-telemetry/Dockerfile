# syntax=docker/dockerfile:1
FROM node:26-alpine@sha256:5f34ae846dc28d3666d2929d94301a3cf79ca946c36f467525ee869dfb171e33 AS builder
WORKDIR /opt/mikrotik-telemetry
COPY rootfs/opt/mikrotik-telemetry/package*.json ./
RUN npm ci --ignore-scripts
COPY rootfs/opt/mikrotik-telemetry/ ./
RUN npm run check && npm test && npm run build && npm prune --omit=dev --ignore-scripts

FROM node:26-alpine@sha256:5f34ae846dc28d3666d2929d94301a3cf79ca946c36f467525ee869dfb171e33
WORKDIR /opt/mikrotik-telemetry
COPY --from=builder /opt/mikrotik-telemetry/package*.json ./
COPY --from=builder /opt/mikrotik-telemetry/node_modules ./node_modules
COPY --from=builder /opt/mikrotik-telemetry/dist ./dist
EXPOSE 19100
ENTRYPOINT ["node", "dist/main.js"]
LABEL org.opencontainers.image.source="https://github.com/JaneJeon/homeassistant-apps"
