# syntax=docker/dockerfile:1
FROM node:24-alpine@sha256:06d7adf3e0ef61a13f1d28682726366f97a15aa1888c934d3ecec86c33918b53 AS builder
WORKDIR /opt/comcast-gateway-telemetry
COPY rootfs/opt/comcast-gateway-telemetry/package*.json ./
RUN npm ci --ignore-scripts
COPY rootfs/opt/comcast-gateway-telemetry/tsconfig.json ./
COPY rootfs/opt/comcast-gateway-telemetry/src ./src
COPY rootfs/opt/comcast-gateway-telemetry/test ./test
RUN npm run check && npm test && npm run build && npm prune --omit=dev --ignore-scripts

FROM node:24-alpine@sha256:06d7adf3e0ef61a13f1d28682726366f97a15aa1888c934d3ecec86c33918b53
WORKDIR /opt/comcast-gateway-telemetry
COPY --from=builder /opt/comcast-gateway-telemetry/package*.json ./
COPY --from=builder /opt/comcast-gateway-telemetry/node_modules ./node_modules
COPY --from=builder /opt/comcast-gateway-telemetry/dist ./dist
EXPOSE 19090
ENTRYPOINT ["node", "dist/main.js"]
LABEL org.opencontainers.image.source="https://github.com/JaneJeon/homeassistant-apps"
