#!/usr/bin/env bash
# Build and deploy the stack. Needs the AWS CLI signed in (aws configure / aws sso login).
#   ALERT_EMAIL=you@example.com deploy/deploy.sh
# Optional: STACK (default bank-rate-radar), AWS_REGION (default ap-southeast-2), BRANDS.
set -euo pipefail
cd "$(dirname "$0")/.."

: "${ALERT_EMAIL:?Set ALERT_EMAIL for budget alerts}"
STACK="${STACK:-bank-rate-radar}"
export AWS_REGION="${AWS_REGION:-ap-southeast-2}"
ACCOUNT="$(aws sts get-caller-identity --query Account --output text)"
ARTIFACTS="${STACK}-artifacts-${ACCOUNT}-${AWS_REGION}"

deploy/build.sh

# A private bucket for the uploaded code; old uploads expire after 7 days.
if ! aws s3api head-bucket --bucket "$ARTIFACTS" 2>/dev/null; then
  aws s3api create-bucket --bucket "$ARTIFACTS" \
    --create-bucket-configuration LocationConstraint="$AWS_REGION" >/dev/null
  aws s3api put-public-access-block --bucket "$ARTIFACTS" --public-access-block-configuration \
    BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
  aws s3api put-bucket-lifecycle-configuration --bucket "$ARTIFACTS" --lifecycle-configuration \
    '{"Rules":[{"ID":"expire","Status":"Enabled","Filter":{},"Expiration":{"Days":7}}]}'
fi

aws cloudformation package --template-file deploy/template.yaml \
  --s3-bucket "$ARTIFACTS" --output-template-file build/packaged.yaml >/dev/null
aws cloudformation deploy --template-file build/packaged.yaml --stack-name "$STACK" \
  --capabilities CAPABILITY_IAM --no-fail-on-empty-changeset \
  --parameter-overrides AlertEmail="$ALERT_EMAIL" Brands="${BRANDS:-}"

aws cloudformation describe-stacks --stack-name "$STACK" \
  --query 'Stacks[0].Outputs[].[OutputKey,OutputValue]' --output table
