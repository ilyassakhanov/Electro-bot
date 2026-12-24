#!/bin/bash
# Delete everything up.sh created, from any partial state. Safe to rerun.
# Usage: scripts/eks/down.sh
# Kubernetes cleanup uses a temporary kubeconfig generated for this cluster only,
# so it can never act on another cluster.
# The describe-cluster argument lists are split into words on purpose.
# shellcheck disable=SC2046
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=common.sh
. "$SCRIPT_DIR/common.sh"

trap 'rm -rf "$TMPD"' EXIT
interrupted() {
  log ""
  log "down.sh INTERRUPTED. Resources may still be billing."
  log "Rerun to finish deleting everything:"
  log "  $(printf '%q' "$SCRIPT_DIR/down.sh")"
  exit 130
}
trap interrupted INT TERM

ERRORS=0
CLUSTER_GONE=0
KCFG="$TMPD/kubeconfig"

fail() { log "ERROR: $*"; ERRORS=$((ERRORS + 1)); }

# try AWS-ARGS...: run a deletion; "not found" is fine, other errors are recorded.
try() {
  local rc=0
  awsq "$@" || rc=$?
  [ "$rc" -eq 1 ] && { fail "aws $1 $2: $ERR"; return 1; }
  return 0
}

# status AWS-ARGS...: STATUS becomes the printed status, "" if not found, or
# UNKNOWN after 5 failed calls in a row.
STATUS=""
status() {
  local rc errors=0
  STATUS=""
  while :; do
    rc=0
    awsq "$@" || rc=$?
    case "$rc" in
      0) STATUS=$OUT; return 0 ;;
      2) return 0 ;;
    esac
    errors=$((errors + 1))
    [ "$errors" -lt 5 ] || break
    sleep "$POLL_SECONDS"
  done
  fail "aws $1 $2: $ERR"
  STATUS=UNKNOWN
}

# delete_when_settled TRIES AWS-ARGS...: a delete call, retried while AWS rejects
# it because another operation is in progress. Returns 0 when accepted (or already
# gone), 2 when still busy after TRIES attempts, 1 on any other error (recorded).
delete_when_settled() {
  local tries=$1 i=0 rc
  shift
  while :; do
    rc=0
    awsq "$@" || rc=$?
    [ "$rc" -eq 1 ] || return 0
    # Attached node groups will not go away by waiting.
    if ! grep -Eq '\((ResourceInUseException|InvalidRequestException)\)' <<<"$ERR" ||
       grep -Eiq 'node ?groups? attached' <<<"$ERR"; then
      fail "aws $1 $2: $ERR"
      return 1
    fi
    i=$((i + 1))
    [ "$i" -lt "$tries" ] || return 2
    log "$1 $2 rejected, retrying: $ERR"
    sleep "$POLL_SECONDS"
  done
}

# wait_gone LABEL AWS-ARGS...: wait until a describe call says "not found".
wait_gone() {
  local label=$1 i=0 errors=0 rc
  shift
  while [ "$i" -lt "$WAIT_TRIES" ]; do
    rc=0
    awsq "$@" || rc=$?
    case "$rc" in
      2) log "$label deleted"; return 0 ;;
      1) errors=$((errors + 1))
         [ "$errors" -lt 5 ] || { fail "cannot read status of $label: $ERR"; return 1; } ;;
      0) errors=0
         case "$OUT" in DELETE_FAILED) fail "$label is DELETE_FAILED"; return 1 ;; esac ;;
    esac
    i=$((i + 1))
    sleep "$POLL_SECONDS"
  done
  fail "timed out waiting for $label to be deleted"
  return 1
}

cluster_args() {
  printf '%s\n' eks describe-cluster --name "$CLUSTER" --query cluster.status --output text
}

kube() { kubectl --kubeconfig "$KCFG" "$@"; }

cleanup_kubernetes() {
  local ns out pvs pv left i=0
  if ! command -v kubectl >/dev/null 2>&1 || ! command -v helm >/dev/null 2>&1; then
    fail "kubectl or helm missing: skipping Kubernetes cleanup"
    return 0
  fi
  if ! try eks update-kubeconfig --name "$CLUSTER" --kubeconfig "$KCFG" ||
     ! kube get namespaces --request-timeout=20s >/dev/null 2>&1; then
    log "Cluster unreachable: skipping Kubernetes cleanup (leftover volumes are swept later)"
    return 0
  fi

  log "Removing the release, namespaces and PVCs"
  if ! out=$(helm uninstall my-app --namespace my-app --kubeconfig "$KCFG" --wait --timeout 5m 2>&1); then
    grep -q 'release: not found' <<<"$out" || fail "helm uninstall: $out"
  fi

  pvs=""
  if out=$(kube get pv -o 'jsonpath={range .items[*]}{.metadata.name}{" "}{.spec.claimRef.namespace}{"\n"}{end}' 2>&1); then
    pvs=$(awk '$2 == "my-app" || $2 == "loadtest" { print $1 }' <<<"$out")
  else
    fail "cannot list PersistentVolumes: $out"
  fi

  for ns in my-app loadtest; do
    out=$(kube delete namespace "$ns" --ignore-not-found --timeout=5m 2>&1) || fail "delete namespace $ns: $out"
  done

  while [ -n "$pvs" ] && [ "$i" -lt "$SETTLE_TRIES" ]; do
    left=""
    for pv in $pvs; do
      out=$(kube get pv "$pv" --ignore-not-found -o name 2>&1) || out="$pv"
      [ -z "$out" ] || left="$left $pv"
    done
    pvs=$left
    [ -z "$pvs" ] || { i=$((i + 1)); sleep "$POLL_SECONDS"; }
  done
  [ -z "$pvs" ] || fail "PersistentVolumes still present:$pvs"
}

delete_addons() {
  local addon rc waiting=""
  for addon in $ADDONS; do
    status eks describe-addon --cluster-name "$CLUSTER" --addon-name "$addon" --query addon.status --output text
    [ -n "$STATUS" ] || continue
    if [ "$STATUS" != DELETING ]; then
      log "Deleting add-on $addon"
      rc=0
      delete_when_settled "$ADDON_DELETE_TRIES" eks delete-addon --cluster-name "$CLUSTER" --addon-name "$addon" || rc=$?
      [ "$rc" -ne 2 ] || log "WARNING: add-on $addon is still busy, leaving it to the cluster deletion: $ERR"
      [ "$rc" -eq 0 ] || continue
    fi
    waiting="$waiting $addon"
  done
  for addon in $waiting; do
    wait_gone "add-on $addon" eks describe-addon --cluster-name "$CLUSTER" --addon-name "$addon" \
      --query addon.status --output text || true
  done
}

delete_nodegroup() {
  local rc
  status eks describe-nodegroup --cluster-name "$CLUSTER" --nodegroup-name "$NODEGROUP" \
    --query nodegroup.status --output text
  [ -n "$STATUS" ] || return 0
  if [ "$STATUS" != DELETING ]; then
    log "Deleting node group $NODEGROUP"
    rc=0
    delete_when_settled "$WAIT_TRIES" eks delete-nodegroup --cluster-name "$CLUSTER" --nodegroup-name "$NODEGROUP" || rc=$?
    [ "$rc" -ne 2 ] || fail "node group $NODEGROUP is still busy: $ERR"
    [ "$rc" -eq 0 ] || return 0
  fi
  wait_gone "node group $NODEGROUP" eks describe-nodegroup --cluster-name "$CLUSTER" \
    --nodegroup-name "$NODEGROUP" --query nodegroup.status --output text || true
}

delete_cluster() {
  local i=0 rc cluster_status
  status $(cluster_args)
  # A cluster that is still being created or updated cannot be deleted yet.
  while { [ "$STATUS" = CREATING ] || [ "$STATUS" = UPDATING ]; } && [ "$i" -lt "$WAIT_TRIES" ]; do
    log "Cluster is $STATUS, waiting"
    i=$((i + 1))
    sleep "$POLL_SECONDS"
    status $(cluster_args)
  done
  # delete_addons and delete_nodegroup reuse STATUS.
  cluster_status=$STATUS
  if [ -z "$cluster_status" ]; then CLUSTER_GONE=1; return 0; fi
  [ "$cluster_status" != UNKNOWN ] || return 0

  [ "$cluster_status" = DELETING ] || cleanup_kubernetes
  delete_addons
  delete_nodegroup
  if [ "$cluster_status" != DELETING ]; then
    log "Deleting cluster $CLUSTER"
    rc=0
    delete_when_settled "$WAIT_TRIES" eks delete-cluster --name "$CLUSTER" || rc=$?
    [ "$rc" -ne 2 ] || fail "cluster $CLUSTER is still busy: $ERR"
    [ "$rc" -eq 0 ] || return 0
  fi
  if wait_gone "cluster $CLUSTER" $(cluster_args); then CLUSTER_GONE=1; fi
}

delete_role() {
  local role=$1 policy profile
  status iam get-role --role-name "$role" --query Role.RoleName --output text
  [ -n "$STATUS" ] || return 0
  log "Deleting IAM role $role"
  try iam list-attached-role-policies --role-name "$role" --query 'AttachedPolicies[].PolicyArn' --output text || return 0
  for policy in $OUT; do
    try iam detach-role-policy --role-name "$role" --policy-arn "$policy" || true
  done
  try iam list-instance-profiles-for-role --role-name "$role" \
    --query 'InstanceProfiles[].InstanceProfileName' --output text || return 0
  for profile in $OUT; do
    try iam remove-role-from-instance-profile --instance-profile-name "$profile" --role-name "$role" || true
  done
  try iam delete-role --role-name "$role" || true
}

# Filters matching volumes that belong to this cluster, one per line.
# The Project tag comes from the gp3 StorageClass applied by up.sh.
volume_filters() {
  printf '%s\n' \
    "Name=tag:kubernetes.io/cluster/$CLUSTER,Values=owned" \
    "Name=tag:ebs.csi.aws.com/cluster-name,Values=$CLUSTER" \
    "Name=tag:$TAG_KEY,Values=$TAG_VALUE"
}

delete_volumes() {
  local filter volume
  for filter in $(volume_filters); do
    try ec2 describe-volumes --filters "$filter" Name=status,Values=available \
      --query 'Volumes[].VolumeId' --output text || continue
    for volume in $OUT; do
      log "Deleting leftover volume $volume"
      try ec2 delete-volume --volume-id "$volume" || true
    done
  done
}

# --- verification ----------------------------------------------------------

REMAINING=""
CHECK_ERRORS=""

# check KIND AWS-ARGS...: whatever the call prints still exists.
check() {
  local kind=$1 rc=0 item
  shift
  awsq "$@" || rc=$?
  case "$rc" in
    0) for item in $OUT; do
         [ "$item" = None ] && continue
         case "$REMAINING" in *" $kind:$item"$'\n'*) ;; *) REMAINING="$REMAINING $kind:$item"$'\n' ;; esac
       done ;;
    1) CHECK_ERRORS="$CHECK_ERRORS aws $1 $2: $ERR"$'\n' ;;
  esac
}

check_load_balancers() {
  local arn name query
  query="TagDescriptions[?Tags[?Key=='kubernetes.io/cluster/$CLUSTER' || Key=='elbv2.k8s.aws/cluster' && Value=='$CLUSTER' || Key=='$TAG_KEY' && Value=='$TAG_VALUE']]"
  if try elbv2 describe-load-balancers --query 'LoadBalancers[].LoadBalancerArn' --output text; then
    for arn in $OUT; do
      check load-balancer elbv2 describe-tags --resource-arns "$arn" --query "$query.ResourceArn" --output text
    done
  fi
  if try elb describe-load-balancers --query 'LoadBalancerDescriptions[].LoadBalancerName' --output text; then
    for name in $OUT; do
      check load-balancer elb describe-tags --load-balancer-names "$name" --query "$query.LoadBalancerName" --output text
    done
  fi
}

find_remaining() {
  local filter role
  REMAINING=""
  CHECK_ERRORS=""
  check cluster eks describe-cluster --name "$CLUSTER" --query cluster.name --output text
  for filter in "Name=tag:eks:cluster-name,Values=$CLUSTER" \
      "Name=tag:kubernetes.io/cluster/$CLUSTER,Values=owned" "Name=tag:$TAG_KEY,Values=$TAG_VALUE"; do
    check instance ec2 describe-instances --filters "$filter" \
      Name=instance-state-name,Values=pending,running,shutting-down,stopping,stopped \
      --query 'Reservations[].Instances[].InstanceId' --output text
  done
  for filter in $(volume_filters); do
    check volume ec2 describe-volumes --filters "$filter" --query 'Volumes[].VolumeId' --output text
  done
  for filter in "Name=tag:cluster.k8s.amazonaws.com/name,Values=$CLUSTER" \
      "Name=tag:kubernetes.io/cluster/$CLUSTER,Values=owned" "Name=tag:$TAG_KEY,Values=$TAG_VALUE" \
      "Name=description,Values=Amazon EKS $CLUSTER"; do
    check network-interface ec2 describe-network-interfaces --filters "$filter" \
      --query 'NetworkInterfaces[].NetworkInterfaceId' --output text
  done
  check security-group ec2 describe-security-groups --filters "Name=tag:aws:eks:cluster-name,Values=$CLUSTER" \
    --query 'SecurityGroups[].GroupId' --output text
  check_load_balancers
  check log-group logs describe-log-groups --log-group-name-prefix "/aws/eks/$CLUSTER/" \
    --query 'logGroups[].logGroupName' --output text
  check log-group logs describe-log-groups --log-group-name-prefix "/aws/containerinsights/$CLUSTER/" \
    --query 'logGroups[].logGroupName' --output text
  check launch-template ec2 describe-launch-templates --launch-template-names "$NODEGROUP" \
    --query 'LaunchTemplates[].LaunchTemplateName' --output text
  for role in "$CLUSTER_ROLE" "$NODE_ROLE" "$EBS_ROLE"; do
    check role iam get-role --role-name "$role" --query Role.RoleName --output text
  done
}

# Network interfaces and security groups are never deleted automatically.
print_manual_commands() {
  local item header=0
  for item in $REMAINING; do
    case "$item" in
      network-interface:*|security-group:*) ;;
      *) continue ;;
    esac
    [ "$header" -eq 1 ] || { log "Check these, then delete them by hand:"; header=1; }
    case "$item" in
      network-interface:*)
        log "  aws ec2 delete-network-interface --region $AWS_REGION --network-interface-id ${item#*:}" ;;
      security-group:*)
        log "  aws ec2 delete-security-group --region $AWS_REGION --group-id ${item#*:}" ;;
    esac
  done
}

require_tools aws
require_account

delete_cluster
if [ "$CLUSTER_GONE" -eq 1 ]; then
  try ec2 delete-launch-template --launch-template-name "$NODEGROUP" || true
  for role in "$CLUSTER_ROLE" "$NODE_ROLE" "$EBS_ROLE"; do
    delete_role "$role"
  done
else
  fail "cluster $CLUSTER still exists: keeping its launch template and IAM roles; rerun down.sh"
fi

log "Verifying that nothing is left"
i=1
while :; do
  delete_volumes
  find_remaining
  [ -z "$REMAINING" ] && break
  # Instances, volumes and ENIs take a while to go; give them time.
  { [ "$i" -lt "$SETTLE_TRIES" ] && [ "$CLUSTER_GONE" -eq 1 ]; } || break
  i=$((i + 1))
  sleep "$POLL_SECONDS"
done

[ -z "$CHECK_ERRORS" ] || fail "verification incomplete:"$'\n'"$CHECK_ERRORS"
if [ -n "$REMAINING" ]; then
  log "STILL PRESENT (may still be billing):"
  printf '%s' "$REMAINING" >&2
  print_manual_commands
  ERRORS=$((ERRORS + 1))
fi
if [ "$ERRORS" -ne 0 ]; then
  log "down.sh finished with $ERRORS error(s). Fix the cause and rerun it."
  exit 1
fi
log "Done: nothing left for $CLUSTER."
