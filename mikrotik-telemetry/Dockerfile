# syntax=docker/dockerfile:1
FROM node:26-alpine@sha256:454d0b047f8c94058fee4e5c4c05c6ff84eb61989321c334cbb6f343f295a9eb AS builder
WORKDIR /opt/mikrotik-telemetry
COPY rootfs/opt/mikrotik-telemetry/package*.json ./
RUN npm ci --ignore-scripts
COPY rootfs/opt/mikrotik-telemetry/ ./
RUN npm run check && npm test && npm run build && npm prune --omit=dev --ignore-scripts

FROM node:26-alpine@sha256:454d0b047f8c94058fee4e5c4c05c6ff84eb61989321c334cbb6f343f295a9eb
WORKDIR /opt/mikrotik-telemetry
COPY --from=builder /opt/mikrotik-telemetry/package*.json ./
COPY --from=builder /opt/mikrotik-telemetry/node_modules ./node_modules
COPY --from=builder /opt/mikrotik-telemetry/dist ./dist
EXPOSE 19100
ENTRYPOINT ["node", "dist/main.js"]
LABEL org.opencontainers.image.source="https://github.com/JaneJeon/homeassistant-apps"
