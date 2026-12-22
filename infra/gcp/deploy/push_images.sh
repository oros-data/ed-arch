#!/bin/sh
set -eu
cd "$(dirname "$0")/../../.."
: "${REGISTRY:?set REGISTRY to the artifact_registry_url output of infra/gcp}"
if [ -n "$(git status --porcelain --untracked-files=all -- . ':(exclude,glob)gha-creds-*.json')" ]; then
  echo "push_images: the working tree has uncommitted changes; commit them so the tag names exactly what the images contain" >&2
  exit 1
fi
tag=$(git rev-parse --short=12 HEAD)
gcloud auth configure-docker "${REGISTRY%%/*}" --quiet >&2
for service in receiver processor reprocessor; do
  image="$REGISTRY/$service:$tag"
  if gcloud artifacts docker images describe "$image" >/dev/null 2>&1; then
    echo "push_images: $image already exists and tags are immutable, kept" >&2
    continue
  fi
  docker build --platform linux/amd64 --file "$service/Dockerfile" --tag "$image" . >&2
  docker push "$image" >&2
done
echo "$tag"
