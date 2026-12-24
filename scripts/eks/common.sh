# Shared settings and helpers for up.sh and down.sh. Source it, do not run it.
# Targets macOS /bin/bash 3.2.
# The settings are used by the scripts that source this file.
# shellcheck disable=SC2034
set -euo pipefail

export AWS_PAGER=""
export AWS_REGION="eu-central-1"
export AWS_DEFAULT_REGION="$AWS_REGION"

ACCOUNT_ID="071777935195"
CLUSTER="electro-loadtest"
K8S_VERSION="1.36"
NODEGROUP="electro-loadtest-nodes"   # also the launch template name
INSTANCE_TYPE="m7i-flex.large"
AMI_TYPE="AL2023_x86_64_STANDARD"
DISK_GIB=20
TAG_KEY="Project"
TAG_VALUE="electro-loadtest"
CLUSTER_ROLE="electro-loadtest-cluster"
NODE_ROLE="electro-loadtest-node"
EBS_ROLE="electro-loadtest-ebs-csi"
ADDONS="eks-pod-identity-agent aws-ebs-csi-driver metrics-server"
EBS_SA="ebs-csi-controller-sa"

# Overridable so tests run fast.
POLL_SECONDS="${POLL_SECONDS:-10}"
WAIT_TRIES="${WAIT_TRIES:-180}"      # 30 minutes
IAM_TRIES="${IAM_TRIES:-12}"
ADDON_DELETE_TRIES=5
SETTLE_TRIES="${SETTLE_TRIES:-30}"   # PVs, volumes and ENIs disappearing
JOB_POLL_SECONDS="${JOB_POLL_SECONDS:-2}"  # checking on up.sh's background jobs

NOT_FOUND_RE='\((ResourceNotFoundException|NoSuchEntity|InvalidVolume\.NotFound|InvalidLaunchTemplateName\.NotFoundException)\)'

TMPD=$(mktemp -d "${TMPDIR:-/tmp}/electro-eks.XXXXXX")
OUT=""
ERR=""

log() { printf '%s\n' "$*" >&2; }
die() { log "ERROR: $*"; exit 1; }
role_arn() { printf 'arn:aws:iam::%s:role/%s' "$ACCOUNT_ID" "$1"; }

# awsq ARGS...: run aws; stdout in OUT, stderr in ERR.
# Returns 0 on success, 2 for "not found", 1 for any other error.
awsq() {
  local rc=0 errfile
  errfile=$(mktemp "$TMPD/err.XXXXXX")
  OUT=$(aws "$@" 2>"$errfile") || rc=$?
  ERR=$(cat "$errfile")
  rm -f "$errfile"
  [ "$rc" -eq 0 ] && return 0
  if grep -Eq "$NOT_FOUND_RE" <<<"$ERR"; then return 2; fi
  return 1
}

require_tools() {
  local tool
  for tool in "$@"; do
    command -v "$tool" >/dev/null 2>&1 || die "$tool not found on PATH"
  done
}

require_account() {
  local account
  account=$(aws sts get-caller-identity --query Account --output text) || die "cannot identify the AWS caller"
  [ "$account" = "$ACCOUNT_ID" ] || die "refusing to run: AWS account is $account, expected $ACCOUNT_ID"
}
