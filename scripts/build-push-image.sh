#!/usr/bin/env bash
# build-push-image.sh — Build the Odysseus Docker image and push it to a registry.
#
# The odysseus app image is the only locally-built image in docker-compose.yml
# (chromadb/searxng/ntfy are pulled). This script builds it for x86 (amd64)
# OR ARM (arm64) — exactly one, your pick — tags it, and pushes it to the
# registry of your choice.
#
# Interactive by default: missing values are asked for in the console.
# Every prompt can be preset via CLI flags for non-interactive use (CI):
#
# USAGE
#   scripts/build-push-image.sh                                    # fully interactive
#   scripts/build-push-image.sh --registry docker.io/myuser --arch amd64
#   scripts/build-push-image.sh -r ghcr.io/myorg -a arm64 -t v1.2.3
#   scripts/build-push-image.sh -r ghcr.io/myorg -a both --non-interactive
#   scripts/build-push-image.sh -r localhost:5000 -a amd64 --no-push   # build only
#
# FLAGS
#   -r, --registry REG     Push target prefix, e.g. docker.io/myuser, ghcr.io/myorg,
#                          registry.local:5000. The image name is appended to it.
#   -i, --image NAME       Image name (default: odysseus)
#   -a, --arch ARCH        x86|x86_64|amd64  -> linux/amd64
#                          arm|arm64|aarch64 -> linux/arm64
#   -t, --tag TAG          Version tag (default: short git SHA). ":latest" is always
#                          tagged too unless --no-latest is given.
#       --no-latest        Don't additionally tag/push :latest
#       --no-push          Build only; keep the image in the local Docker (single arch only)
#   -y, --non-interactive  Never prompt: fail if a required value is missing
#   -h, --help             Show this help
#
# NOTES
#   - Pushing requires being logged in first: `docker login <registry-host>`.
#   - Building the FOREIGN architecture (e.g. ARM on an x86 machine) runs the
#     whole build through QEMU emulation — expect it to be 10-20x slower than
#     a native build. If binfmt handlers are missing the script tells you the
#     one-liner to install them. Fastest alternative: run this script natively
#     on an ARM machine.
#   - Native builds use your current builder and share its layer cache with
#     `docker compose build`; emulated cross builds use a dedicated builder
#     that keeps its own cache, so an aborted run resumes where it stopped.

set -euo pipefail
cd "$(dirname "$0")/.."

REGISTRY=""
IMAGE="odysseus"
ARCH=""
TAG=""
WITH_LATEST=1
DO_PUSH=1
INTERACTIVE=1

usage() { sed -n '2,40p' "$0" | sed 's/^# \{0,1\}//'; }

die() { echo "ERROR: $*" >&2; exit 1; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    -r|--registry)        REGISTRY="${2:-}"; shift 2 ;;
    -i|--image)           IMAGE="${2:-}"; shift 2 ;;
    -a|--arch)            ARCH="${2:-}"; shift 2 ;;
    -t|--tag)             TAG="${2:-}"; shift 2 ;;
    --no-latest)          WITH_LATEST=0; shift ;;
    --no-push)            DO_PUSH=0; shift ;;
    -y|--non-interactive) INTERACTIVE=0; shift ;;
    -h|--help)            usage; exit 0 ;;
    *)                    die "Unknown flag: $1 (see --help)" ;;
  esac
done

# Prompts only make sense on a terminal; a pipe implies non-interactive intent.
[[ -t 0 ]] || INTERACTIVE=0

command -v docker >/dev/null || die "docker is not installed / not in PATH"
docker buildx version >/dev/null 2>&1 || die "docker buildx is not available (Docker >= 20.10 required)"

# ---- collect missing inputs -------------------------------------------------

if [[ -z "$REGISTRY" ]]; then
  [[ $INTERACTIVE -eq 1 ]] || die "--registry is required in non-interactive mode"
  read -rp "Push target registry/namespace (e.g. docker.io/myuser, ghcr.io/myorg): " REGISTRY
  [[ -n "$REGISTRY" ]] || die "No registry given"
fi
REGISTRY="${REGISTRY%/}"

if [[ -z "$ARCH" ]]; then
  [[ $INTERACTIVE -eq 1 ]] || die "--arch is required in non-interactive mode (amd64|arm64)"
  echo "Which architecture should be built?"
  echo "  1) x86  (linux/amd64)"
  echo "  2) ARM  (linux/arm64)"
  read -rp "Choice [1-2]: " choice
  case "$choice" in
    1) ARCH="amd64" ;;
    2) ARCH="arm64" ;;
    *) die "Invalid choice: ${choice}" ;;
  esac
fi

case "$(echo "$ARCH" | tr '[:upper:]' '[:lower:]')" in
  x86|x86_64|amd64|intel) PLATFORMS="linux/amd64" ;;
  arm|arm64|aarch64)      PLATFORMS="linux/arm64" ;;
  both|all|multi)         die "Multi-arch builds are not supported — pick ONE of amd64|arm64 and run the script once per architecture" ;;
  *) die "Unknown arch '$ARCH' (use amd64|arm64)" ;;
esac

if [[ -z "$TAG" ]]; then
  TAG="$(git rev-parse --short HEAD 2>/dev/null || date +%Y%m%d)"
fi

# ---- builder + emulation checks --------------------------------------------

HOST_ARCH="$(uname -m)"          # x86_64 | aarch64 | arm64 ...
case "$HOST_ARCH" in
  x86_64) NATIVE="linux/amd64" ;;
  aarch64|arm64) NATIVE="linux/arm64" ;;
  *) NATIVE="" ;;
esac

needs_emulation=0
for p in ${PLATFORMS//,/ }; do
  [[ "$p" != "$NATIVE" ]] && needs_emulation=1
done

if [[ $needs_emulation -eq 1 ]]; then
  # QEMU binfmt handlers must be registered for foreign-arch builds.
  if [[ ! -e /proc/sys/fs/binfmt_misc/qemu-aarch64 && ! -e /proc/sys/fs/binfmt_misc/qemu-x86_64 ]]; then
    echo "Cross-building for a foreign architecture needs QEMU binfmt handlers." >&2
    echo "Install them once with:" >&2
    echo "    docker run --privileged --rm tonistiigi/binfmt --install all" >&2
    if [[ $INTERACTIVE -eq 1 ]]; then
      read -rp "Run this now? [y/N]: " ans
      [[ "$ans" =~ ^[yY] ]] || die "Aborted — install binfmt handlers first"
      docker run --privileged --rm tonistiigi/binfmt --install all
    else
      die "Missing QEMU binfmt handlers (see command above)"
    fi
  fi
fi

BUILDER_ARGS=()
if [[ $needs_emulation -eq 1 ]]; then
  # Emulated cross builds (e.g. ARM on an x86 host) run on a dedicated
  # docker-container builder so their (huge, slow-to-fill) QEMU layer cache
  # survives aborts and doesn't pollute other projects' builders. Only the ONE
  # selected platform is built — the builder name is historic, kept so caches
  # from earlier runs are still reused.
  BUILDER="odysseus-multiarch"
  if ! docker buildx inspect "$BUILDER" >/dev/null 2>&1; then
    echo "Creating dedicated cross-build builder '$BUILDER' (one-time)..."
    docker buildx create --name "$BUILDER" --driver docker-container >/dev/null
  fi
  BUILDER_ARGS=(--builder "$BUILDER")
  echo "Emulated cross build for $PLATFORMS via QEMU — this is much slower than a native build."
fi

# ---- summary + confirmation -------------------------------------------------

REF="$REGISTRY/$IMAGE"
TAG_ARGS=(-t "$REF:$TAG")
[[ $WITH_LATEST -eq 1 ]] && TAG_ARGS+=(-t "$REF:latest")

echo
echo "  Image:      $REF"
echo "  Tags:       $TAG$( [[ $WITH_LATEST -eq 1 ]] && echo ', latest' )"
echo "  Platforms:  $PLATFORMS"
echo "  Action:     $( [[ $DO_PUSH -eq 1 ]] && echo 'build + push' || echo 'build only (local)' )"
echo

if [[ $INTERACTIVE -eq 1 ]]; then
  read -rp "Proceed? [Y/n]: " ans
  [[ "$ans" =~ ^[nN] ]] && { echo "Aborted."; exit 0; }
fi

# ---- build (and push) --------------------------------------------------------

# --load is required whenever the selected builder uses the docker-container
# driver (which may also be the machine's default builder) — without it the
# image only lands in the build cache, not in the local Docker image store.
OUTPUT_ARGS=()
if [[ $DO_PUSH -eq 1 ]]; then
  OUTPUT_ARGS+=(--push)
else
  OUTPUT_ARGS+=(--load)
fi

# --provenance=false: skip the attestation manifest, which shows up as a bogus
# "unknown/unknown" platform entry in several registry UIs.
if ! docker buildx build \
    ${BUILDER_ARGS[@]+"${BUILDER_ARGS[@]}"} \
    --platform "$PLATFORMS" \
    --provenance=false \
    "${TAG_ARGS[@]}" \
    ${OUTPUT_ARGS[@]+"${OUTPUT_ARGS[@]}"} \
    . ; then
  echo >&2
  [[ $DO_PUSH -eq 1 ]] && echo "Hint: pushing requires prior login: docker login ${REGISTRY%%/*}" >&2
  die "Build failed"
fi

echo
if [[ $DO_PUSH -eq 1 ]]; then
  echo "Pushed: $REF:$TAG$( [[ $WITH_LATEST -eq 1 ]] && echo "  and  $REF:latest" )  ($PLATFORMS)"
else
  echo "Built locally: $REF:$TAG  ($PLATFORMS)"
fi
