#!/usr/bin/env bash
set -euo pipefail

# Agentic framework to be used
AGENT="${AGENT:-OPENCODE}"
AGENT="${AGENT^^}"

image_name="${AGENT}_DOCKER_IMAGE"
workdir="${AGENT}_WORKDIR"

IMAGE_NAME="${!image_name:-${AGENT}-container}"
IMAGE_NAME="${IMAGE_NAME,,}"
WORKDIR="${!workdir:-$(pwd)}"

echo Using $AGENT and $WORKDIR will be mounted into the container

# Forward provider credentials into the container without exposing them in ps.
env_args=()
# Add args here


if ! command -v docker >/dev/null 2>&1; then
  echo "docker is required but was not found on PATH" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Mount the repo at its real path too so host config symlinks
# (~/.config/opencode/agents, ~/.claude/agents, skills) resolve in the container.
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
if [ "$AGENT" == "OPENCODE" ]; then
  # Build image if doesn't exist
  if ! docker image inspect "$IMAGE_NAME" >/dev/null 2>&1; then
    docker build -t "$IMAGE_NAME" \
      --build-arg http_proxy="${http_proxy:-}" \
      --build-arg https_proxy="${https_proxy:-}" \
      --build-arg no_proxy="${no_proxy:-}" \
      -f  $SCRIPT_DIR/Dockerfile.opencode $SCRIPT_DIR
  fi
  exec docker run --rm -it \
    --network=host \
    -v "$WORKDIR:/workspace" \
    -v "$REPO_ROOT:$REPO_ROOT:ro" \
    -v "${HOME}/.config/opencode:/root/.config/opencode" \
    -v "${HOME}/.local/share/opencode:/root/.local/share/opencode" \
    -v /etc/ssl/certs:/etc/ssl/certs:ro \
    -e NODE_EXTRA_CA_CERTS=/etc/ssl/certs/ca-certificates.crt \
    -v "${HOME}/.gitconfig:/root/.gitconfig:ro" \
    -e HOME=/root \
    -e http_proxy="${http_proxy:-}" \
    -e https_proxy="${https_proxy:-}" \
    -e no_proxy="${no_proxy:-}" \
    ${env_args[@]+"${env_args[@]}"} \
    -w /workspace \
    "$IMAGE_NAME" \
    "$@"
elif [ "$AGENT" == "CLAUDE" ]; then
  # Build image if doesn't exist
  if ! docker image inspect "$IMAGE_NAME" >/dev/null 2>&1; then
    docker build -t "$IMAGE_NAME" \
      --build-arg http_proxy="${http_proxy:-}" \
      --build-arg https_proxy="${https_proxy:-}" \
      --build-arg no_proxy="${no_proxy:-}" \
      -f $SCRIPT_DIR/Dockerfile.claude $SCRIPT_DIR
  fi
  exec docker run --rm -it \
    --network=host \
    -v "$WORKDIR:/workspace" \
    -v "$REPO_ROOT:$REPO_ROOT:ro" \
    -v "${HOME}/.claude:/root/.claude" \
    -v /etc/ssl/certs:/etc/ssl/certs:ro \
    -e NODE_EXTRA_CA_CERTS=/etc/ssl/certs/ca-certificates.crt \
    -v "${HOME}/.gitconfig:/root/.gitconfig:ro" \
    -e HOME=/root \
    -e http_proxy="${http_proxy:-}" \
    -e https_proxy="${https_proxy:-}" \
    -e no_proxy="${no_proxy:-}" \
    -w /workspace \
    "$IMAGE_NAME" \
    "$@"
else
echo "INVALID AGENT: $AGENT"
exit
fi

