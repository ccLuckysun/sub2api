ARG GOLANG_IMAGE
ARG ALPINE_IMAGE
FROM --platform=$BUILDPLATFORM ${GOLANG_IMAGE} AS builder
ARG TARGETARCH
ARG CADDY
ARG XCADDY
ARG CLOUDFLARE
RUN --mount=type=cache,target=/go/pkg/mod --mount=type=cache,target=/root/.cache/go-build \
    go install github.com/caddyserver/xcaddy/cmd/xcaddy@${XCADDY} && \
    CGO_ENABLED=0 GOOS=linux GOARCH=$TARGETARCH xcaddy build "$CADDY" \
    --with github.com/caddy-dns/cloudflare@${CLOUDFLARE} --output /caddy
FROM ${ALPINE_IMAGE}
RUN apk add --no-cache ca-certificates
COPY --from=builder /caddy /usr/bin/caddy
ENV XDG_DATA_HOME=/data XDG_CONFIG_HOME=/config
USER 1000:1000
ENTRYPOINT ["/usr/bin/caddy"]
