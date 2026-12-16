# syntax=docker/dockerfile:1

FROM golang:1.27.5-alpine@sha256:5f45016684b61f62471a0fb44e9f5db16a4583df2cd2897c8e601123415c124d AS build

WORKDIR /src

COPY go.mod go.sum ./
RUN go mod download

COPY . .

ARG VERSION=dev

RUN CGO_ENABLED=0 GOOS=linux \
    go build \
    -trimpath \
    -ldflags="-s -w -X main.version=${VERSION}" \
    -o /out/work-items-worker \
    ./worker

# Runtime strategy: docs/reference/runtime-image-strategy.md
FROM alpine:3.25@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e AS runtime

RUN addgroup -S app \
    && adduser -S -G app app

WORKDIR /app

COPY --from=build --chown=app:app /out/work-items-worker /app/work-items-worker

USER app

# The worker serves no application HTTP endpoint. Its health is observed
# through process state, logs, and (when WORKER_METRICS_ADDRESS is set) a
# private Prometheus listener.
ENTRYPOINT ["/app/work-items-worker"]
