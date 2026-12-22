#!/bin/sh
set -eu
cd "$(dirname "$0")/../../.."
: "${REGISTRY:?set REGISTRY to the ecr_registry_prefix output of infra/aws}"
: "${AWS_REGION:?set AWS_REGION to the region infra/aws was applied in}"
if [ -n "$(git status --porcelain --untracked-files=all -- .)" ]; then
  echo "push_images: the working tree has uncommitted changes; commit them so the tag names exactly what the images contain" >&2
  exit 1
fi
tag=$(git rev-parse --short=12 HEAD)
host=${REGISTRY%%/*}
prefix=${REGISTRY#*/}
DOCKER_CONFIG=$(mktemp -d)
export DOCKER_CONFIG
trap 'rm -rf "$DOCKER_CONFIG"' EXIT INT TERM
aws ecr get-login-password --region "$AWS_REGION" | docker login --username AWS --password-stdin "$host" >&2
digest_of() {
  aws ecr describe-images --region "$AWS_REGION" --repository-name "$prefix/$1" --image-ids "imageTag=$tag" \
    --query 'imageDetails[0].imageDigest' --output text 2>/dev/null || true
}
echo "image_tag=$tag"
for service in receiver processor reprocessor migrator; do
  image="$REGISTRY/$service:$tag"
  digest=$(digest_of "$service")
  if [ -n "$digest" ] && [ "$digest" != "None" ]; then
    echo "push_images: $image already exists and tags are immutable, kept" >&2
  else
    docker build --platform linux/amd64 --provenance=false --sbom=false --file "$service/Dockerfile" --tag "$image" . >&2
    docker push "$image" >&2
    digest=$(digest_of "$service")
  fi
  case "$digest" in
    sha256:*) echo "${service}_digest=$digest" ;;
    *)
      echo "push_images: ECR returned no digest for $image; check that the push above succeeded and that the deploy role may ecr:DescribeImages on $prefix/$service" >&2
      exit 1
      ;;
  esac
done
