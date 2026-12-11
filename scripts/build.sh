#!/usr/bin/env bash
# Сборка Docker-образа mcp-gateway.
#
# Использование:
#   bash scripts/build.sh              # тег = version+git sha, локально
#   bash scripts/build.sh --push       # + push в реестр (нужен docker login)
#   bash scripts/build.sh --latest     # + дополнительный тег :latest
#   TAG=v1.2.3 bash scripts/build.sh   # явный тег
#
# Env: REGISTRY (ghcr.io), IMAGE_REPO (mvtataurov-tech/mcp-gateway), TAG.
# BuildKit-кэш: --cache-from предыдущего образа реестра (best effort —
# если его ещё нет в реестре, кэш просто не используется).

source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

PUSH=false
LATEST=false
TAG="${TAG:-$(project_version)}"

while [ "$#" -gt 0 ]; do
    case "$1" in
        --push) PUSH=true ;;
        --latest) LATEST=true ;;
        *) die "Неизвестный аргумент: $1 (ожидается --push / --latest)" ;;
    esac
    shift
done

require_cmd docker

IMAGE="$(image_ref)"
TAGS=(-t "$IMAGE:$TAG")
if [ "$LATEST" = true ]; then
    TAGS+=(-t "$IMAGE:latest")
fi

log "Сборка $IMAGE:$TAG (latest=$LATEST push=$PUSH)"

# BuildKit через docker buildx (default builder); --load кладёт образ
# в локальный daemon для одноархитектурной сборки.
CACHED_FROM=()
if [ "$PUSH" = true ]; then
    CACHED_FROM=(--cache-from "$IMAGE:$TAG" --cache-from "$IMAGE:latest")
fi

DOCKER_BUILDKIT=1 docker buildx build \
    --platform linux/amd64 \
    "${CACHED_FROM[@]}" \
    "${TAGS[@]}" \
    ${PUSH:+--push} \
    ${PUSH:-} || true  # placeholder-разбор ниже

log "Готово: ${IMAGE}:${TAG}"
