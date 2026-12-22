#!/bin/sh
set -eu

usage() {
  echo "usage: $0 --project PROJECT_ID --region REGION --repository OWNER/REPOSITORY [--branch DEPLOY_BRANCH]" >&2
  echo "   or: PROJECT_ID=... REGION=... GITHUB_REPOSITORY=... [DEPLOY_BRANCH=dev] $0" >&2
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --project|--region|--repository|--branch)
      if [ "$#" -lt 2 ]; then
        echo "bootstrap: $1 needs a value" >&2
        usage
        exit 2
      fi
      case "$1" in
        --project) PROJECT_ID="$2" ;;
        --region) REGION="$2" ;;
        --repository) GITHUB_REPOSITORY="$2" ;;
        --branch) DEPLOY_BRANCH="$2" ;;
      esac
      shift 2
      ;;
    *) echo "bootstrap: unknown argument $1" >&2; usage; exit 2 ;;
  esac
done

failed=0
require() {
  if [ -z "$2" ]; then
    echo "bootstrap: $1 is not set; $3" >&2
    failed=1
  fi
}
require PROJECT_ID "${PROJECT_ID:-}" "set it to the id of the Google Cloud project (--project)"
require REGION "${REGION:-}" "set it to the Google Cloud region of the state bucket, chosen by you (--region)"
require GITHUB_REPOSITORY "${GITHUB_REPOSITORY:-}" "set it to the OWNER/REPOSITORY whose workflows may deploy (--repository)"
if [ "$failed" -ne 0 ]; then
  usage
  exit 2
fi
DEPLOY_BRANCH="${DEPLOY_BRANCH:-dev}"
POOL_ID="github"
PROVIDER_ID="ed-arch"
DEPLOY_SA_ID="ed-arch-deploy"
PLAN_SA_ID="ed-arch-plan"

gcloud config set project "$PROJECT_ID"
PROJECT_NUMBER=$(gcloud projects describe "$PROJECT_ID" --format="value(projectNumber)")
STATE_BUCKET="${STATE_BUCKET:-ed-arch-tfstate-$PROJECT_NUMBER}"
DEPLOY_SA="$DEPLOY_SA_ID@$PROJECT_ID.iam.gserviceaccount.com"
PLAN_SA="$PLAN_SA_ID@$PROJECT_ID.iam.gserviceaccount.com"
POOL="projects/$PROJECT_NUMBER/locations/global/workloadIdentityPools/$POOL_ID"

echo "bootstrap: enabling the APIs the bootstrap itself uses"
gcloud services enable \
  cloudresourcemanager.googleapis.com \
  iam.googleapis.com \
  iamcredentials.googleapis.com \
  serviceusage.googleapis.com \
  storage.googleapis.com \
  sts.googleapis.com

echo "bootstrap: state bucket gs://$STATE_BUCKET"
if ! gcloud storage buckets describe "gs://$STATE_BUCKET" >/dev/null 2>&1; then
  gcloud storage buckets create "gs://$STATE_BUCKET" \
    --location="$REGION" \
    --uniform-bucket-level-access \
    --public-access-prevention
fi
gcloud storage buckets update "gs://$STATE_BUCKET" --versioning

echo "bootstrap: Workload Identity pool $POOL_ID and provider $PROVIDER_ID for $GITHUB_REPOSITORY"
if ! gcloud iam workload-identity-pools describe "$POOL_ID" --location=global >/dev/null 2>&1; then
  gcloud iam workload-identity-pools create "$POOL_ID" \
    --location=global \
    --display-name="GitHub Actions"
fi
MAPPING="google.subject=assertion.sub"
MAPPING="$MAPPING,attribute.repository=assertion.repository"
MAPPING="$MAPPING,attribute.can_deploy=(assertion.event_name == 'workflow_dispatch' || assertion.event_name == 'push') && (assertion.ref == 'refs/heads/$DEPLOY_BRANCH' || assertion.ref.startsWith('refs/tags/v')) ? 'true' : 'false'"
MAPPING="$MAPPING,attribute.can_plan=assertion.event_name == 'pull_request' ? 'true' : 'false'"
CONDITION="assertion.repository == '$GITHUB_REPOSITORY'"
if gcloud iam workload-identity-pools providers describe "$PROVIDER_ID" --location=global --workload-identity-pool="$POOL_ID" >/dev/null 2>&1; then
  gcloud iam workload-identity-pools providers update-oidc "$PROVIDER_ID" \
    --location=global \
    --workload-identity-pool="$POOL_ID" \
    --attribute-mapping="$MAPPING" \
    --attribute-condition="$CONDITION"
else
  gcloud iam workload-identity-pools providers create-oidc "$PROVIDER_ID" \
    --location=global \
    --workload-identity-pool="$POOL_ID" \
    --display-name="GitHub $GITHUB_REPOSITORY" \
    --issuer-uri="https://token.actions.githubusercontent.com" \
    --attribute-mapping="$MAPPING" \
    --attribute-condition="$CONDITION"
fi

echo "bootstrap: service accounts $DEPLOY_SA and $PLAN_SA"
if ! gcloud iam service-accounts describe "$DEPLOY_SA" >/dev/null 2>&1; then
  gcloud iam service-accounts create "$DEPLOY_SA_ID" \
    --display-name="ed-arch deploy" \
    --description="Runs the GitHub deploy workflow: applies infra/gcp and infra/gcp/services, pushes images, runs migrations as ed-arch-migrator and the smoke test."
fi
if ! gcloud iam service-accounts describe "$PLAN_SA" >/dev/null 2>&1; then
  gcloud iam service-accounts create "$PLAN_SA_ID" \
    --display-name="ed-arch plan" \
    --description="Runs tofu plan on pull requests: reads the project and the state, changes nothing."
fi

echo "bootstrap: roles of $DEPLOY_SA"
for role in \
  roles/artifactregistry.admin \
  roles/browser \
  roles/cloudscheduler.admin \
  roles/cloudsql.admin \
  roles/datastore.owner \
  roles/iam.roleAdmin \
  roles/iam.serviceAccountAdmin \
  roles/monitoring.alertPolicyEditor \
  roles/pubsub.admin \
  roles/resourcemanager.projectIamAdmin \
  roles/run.admin \
  roles/secretmanager.admin \
  roles/serviceusage.serviceUsageAdmin
do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" \
    --member="serviceAccount:$DEPLOY_SA" --role="$role" --condition=None --quiet >/dev/null
done
gcloud storage buckets add-iam-policy-binding "gs://$STATE_BUCKET" \
  --member="serviceAccount:$DEPLOY_SA" --role=roles/storage.objectAdmin >/dev/null

echo "bootstrap: roles of $PLAN_SA"
for role in roles/viewer roles/iam.securityReviewer; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" \
    --member="serviceAccount:$PLAN_SA" --role="$role" --condition=None --quiet >/dev/null
done
gcloud storage buckets add-iam-policy-binding "gs://$STATE_BUCKET" \
  --member="serviceAccount:$PLAN_SA" --role=roles/storage.objectViewer >/dev/null

echo "bootstrap: who may become each service account through the pool"
gcloud iam service-accounts add-iam-policy-binding "$DEPLOY_SA" \
  --role=roles/iam.workloadIdentityUser \
  --member="principalSet://iam.googleapis.com/$POOL/attribute.can_deploy/true" >/dev/null
gcloud iam service-accounts add-iam-policy-binding "$PLAN_SA" \
  --role=roles/iam.workloadIdentityUser \
  --member="principalSet://iam.googleapis.com/$POOL/attribute.can_plan/true" >/dev/null

echo
echo "bootstrap: done. Create these GitHub repository variables (Settings > Secrets and variables > Actions > Variables):"
echo "gh variable set GCP_PROJECT_ID --repo $GITHUB_REPOSITORY --body $PROJECT_ID"
echo "gh variable set GCP_REGION --repo $GITHUB_REPOSITORY --body $REGION"
echo "gh variable set GCP_WORKLOAD_IDENTITY_PROVIDER --repo $GITHUB_REPOSITORY --body $POOL/providers/$PROVIDER_ID"
echo "gh variable set GCP_DEPLOY_SERVICE_ACCOUNT --repo $GITHUB_REPOSITORY --body $DEPLOY_SA"
echo "gh variable set GCP_PLAN_SERVICE_ACCOUNT --repo $GITHUB_REPOSITORY --body $PLAN_SA"
echo "gh variable set GCP_STATE_BUCKET --repo $GITHUB_REPOSITORY --body $STATE_BUCKET"
