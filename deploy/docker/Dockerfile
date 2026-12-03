# Optional: the MCP server as a non-root container. The primary deploy is deploy/alpine/ (OpenRC).
#   docker build -f deploy/docker/Dockerfile -t mcp-server-onkyo .
#   docker run --rm -v onkyo-data:/data mcp-server-onkyo discover      # needs --network host (see below)
#   docker run -d --name onkyo -p 127.0.0.1:8711:8711 -v onkyo-data:/data -e MCP_HTTP_BIND=0.0.0.0 \
#     -e ONKYO_HOSTS=192.0.2.10 -e CF_ACCESS_TEAM_DOMAIN=... -e CF_ACCESS_AUD=... mcp-server-onkyo
# Binding 0.0.0.0 inside the container requires the Cloudflare Access settings (remote.py refuses otherwise).
# The container needs TCP 60128 to each receiver. `discover` (a UDP broadcast) only works with --network host.
FROM python:3.12-alpine AS builder
RUN apk add --no-cache build-base linux-headers
WORKDIR /build
COPY . .
RUN pip wheel --no-cache-dir --wheel-dir=/wheels .

FROM python:3.12-alpine
RUN addgroup -S mcp && adduser -S -G mcp -u 10001 mcp \
    && mkdir /data && chown mcp:mcp /data
WORKDIR /app
COPY --from=builder /wheels /wheels
RUN pip install --no-cache-dir /wheels/*.whl && rm -rf /wheels
USER 10001
# The receiver list (config.json); the server writes nothing else to disk.
ENV ONKYO_CONFIG_DIR=/data
VOLUME /data
EXPOSE 8711
HEALTHCHECK --interval=30s --timeout=3s CMD wget -qO- http://127.0.0.1:8711/healthz || exit 1
ENTRYPOINT ["mcp-server-onkyo"]
CMD ["serve", "--http"]
