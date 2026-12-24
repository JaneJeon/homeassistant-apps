# syntax=docker/dockerfile:1
FROM node:26-alpine@sha256:5f34ae846dc28d3666d2929d94301a3cf79ca946c36f467525ee869dfb171e33 AS builder
WORKDIR /opt/xfinity-gateway-telemetry
COPY rootfs/opt/xfinity-gateway-telemetry/package*.json ./
RUN npm ci --ignore-scripts
COPY rootfs/opt/xfinity-gateway-telemetry/tsconfig.json ./
COPY rootfs/opt/xfinity-gateway-telemetry/src ./src
COPY rootfs/opt/xfinity-gateway-telemetry/test ./test
RUN npm run check && npm test && npm run build && npm prune --omit=dev --ignore-scripts

FROM node:26-alpine@sha256:5f34ae846dc28d3666d2929d94301a3cf79ca946c36f467525ee869dfb171e33
WORKDIR /opt/xfinity-gateway-telemetry
COPY --from=builder /opt/xfinity-gateway-telemetry/package*.json ./
COPY --from=builder /opt/xfinity-gateway-telemetry/node_modules ./node_modules
COPY --from=builder /opt/xfinity-gateway-telemetry/dist ./dist
EXPOSE 19090
ENTRYPOINT ["node", "dist/main.js"]
LABEL org.opencontainers.image.source="https://github.com/JaneJeon/homeassistant-apps"
