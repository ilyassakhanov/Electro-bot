#!/bin/bash
# Create the temporary EKS cluster. Safe to rerun after a partial failure.
# Usage: EKS_KUBECONFIG=/path/to/kubeconfig scripts/eks/up.sh
# The describe-cluster argument lists are split into words on purpose.
# shellcheck disable=SC2046
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=common.sh
. "$SCRIPT_DIR/common.sh"

STARTED=0
PIDS=""

on_exit() {
  local rc=$?
  if [ "$rc" -ne 0 ]; then
    # shellcheck disable=SC2086
    [ -z "$PIDS" ] || kill $PIDS 2>/dev/null || true
    if [ "$STARTED" -eq 1 ]; then
      log ""
      log "up.sh FAILED. Resources may still be billing. Nothing was deleted automatically."
      log "Rerun up.sh, or delete everything with:"
      log "  $(printf '%q' "$SCRIPT_DIR/down.sh")"
    fi
  fi
  rm -rf "$TMPD"
}
trap on_exit EXIT
trap 'exit 130' INT TERM

check_kubeconfig_path() {
  [ -n "${EKS_KUBECONFIG:-}" ] || die "set EKS_KUBECONFIG to the kubeconfig file to write"
  case "$EKS_KUBECONFIG" in *:*) die "EKS_KUBECONFIG must be a single file path";; esac
  local dir base home_kube
  base=$(basename "$EKS_KUBECONFIG")
  dir=$(cd "$(dirname "$EKS_KUBECONFIG")" 2>/dev/null && pwd -P) || die "directory of EKS_KUBECONFIG does not exist"
  home_kube=$(cd "$HOME/.kube" 2>/dev/null && pwd -P) || home_kube="$HOME/.kube"
  if { [ "$dir" = "$home_kube" ] && [ "$base" = "config" ]; } || [ "$EKS_KUBECONFIG" -ef "$HOME/.kube/config" ]; then
    die "EKS_KUBECONFIG must not be ~/.kube/config"
  fi
  EKS_KUBECONFIG="$dir/$base"
  export EKS_KUBECONFIG
  export KUBECONFIG="$EKS_KUBECONFIG"
}

# Retry an aws call while IAM changes are still propagating.
retry_iam() {
  local i=1 rc
  while :; do
    rc=0
    awsq "$@" || rc=$?
    [ "$rc" -eq 0 ] && return 0
    if [ "$i" -lt "$IAM_TRIES" ] && grep -Eiq \
        'could not be assumed|cannot be assumed|unable to assume|not authorized to (assume|perform: sts)|NoSuchEntity|trust (policy|relationship)|InvalidParameterException.*role' <<<"$ERR"; then
      log "IAM not propagated yet, retry $i/$IAM_TRIES ($1 $2)"
      i=$((i + 1))
      sleep "$POLL_SECONDS"
      continue
    fi
    log "$ERR"
    return 1
  done
}

# print_health AWS-ARGS...: show why a node group or add-on is unhealthy.
print_health() {
  if awsq "$@" --output json; then
    log "Health issues: $OUT"
  else
    log "Could not read health issues: $ERR"
  fi
}

nodegroup_health() {
  print_health eks describe-nodegroup --cluster-name "$CLUSTER" --nodegroup-name "$NODEGROUP" \
    --query nodegroup.health.issues
}

addon_health() { # uses the caller's $addon
  print_health eks describe-addon --cluster-name "$CLUSTER" --addon-name "$addon" \
    --query addon.health.issues
}

# give_up MESSAGE: run the caller's ON_FAIL hook, then die.
give_up() {
  [ -z "${ON_FAIL:-}" ] || "$ON_FAIL"
  die "$1"
}

# wait_active LABEL AWS-ARGS...: poll a describe call that prints a status.
# DEGRADED is treated as transient: add-ons report it while nodes are joining.
wait_active() {
  local label=$1 i=0 errors=0 rc
  shift
  while [ "$i" -lt "$WAIT_TRIES" ]; do
    rc=0
    awsq "$@" || rc=$?
    if [ "$rc" -eq 0 ]; then
      errors=0
      case "$OUT" in
        ACTIVE) log "$label is ACTIVE"; return 0 ;;
        *FAILED|DELETING) give_up "$label is $OUT" ;;
      esac
    else
      errors=$((errors + 1))
      [ "$errors" -lt 5 ] || die "cannot read status of $label: $ERR"
    fi
    i=$((i + 1))
    sleep "$POLL_SECONDS"
  done
  give_up "timed out waiting for $label (last status: $OUT)"
}

# wait_update ID: follow a cluster config update until it finishes.
wait_update() {
  local id=$1 i=0 errors=0 rc
  while [ "$i" -lt "$WAIT_TRIES" ]; do
    rc=0
    awsq eks describe-update --name "$CLUSTER" --update-id "$id" --query update.status --output text || rc=$?
    if [ "$rc" -eq 0 ]; then
      errors=0
      case "$OUT" in
        Successful) log "Cluster update finished"; return 0 ;;
        Failed|Cancelled) die "cluster update $id is $OUT" ;;
      esac
    else
      errors=$((errors + 1))
      [ "$errors" -lt 5 ] || die "cannot read cluster update $id: $ERR"
    fi
    i=$((i + 1))
    sleep "$POLL_SECONDS"
  done
  die "timed out waiting for cluster update $id"
}

wait_deleted() {
  local label=$1 i=0 rc
  shift
  while [ "$i" -lt "$WAIT_TRIES" ]; do
    rc=0
    awsq "$@" || rc=$?
    [ "$rc" -eq 2 ] && return 0
    case "$OUT" in DELETE_FAILED) die "$label is DELETE_FAILED" ;; esac
    i=$((i + 1))
    sleep "$POLL_SECONDS"
  done
  die "timed out waiting for $label to be deleted"
}

# exists AWS-ARGS...: true/false; any error other than "not found" aborts.
exists() {
  local rc=0
  awsq "$@" || rc=$?
  [ "$rc" -eq 1 ] && die "$ERR"
  [ "$rc" -eq 0 ]
}

ensure_role() { # name principal actions-json policy-arn...
  local name=$1 principal=$2 actions=$3 policy trust
  shift 3
  if ! exists iam get-role --role-name "$name" --query Role.RoleName --output text; then
    trust="{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Principal\":{\"Service\":\"$principal\"},\"Action\":$actions}]}"
    log "Creating IAM role $name"
    aws iam create-role --role-name "$name" --assume-role-policy-document "$trust" \
      --tags "Key=$TAG_KEY,Value=$TAG_VALUE" >/dev/null
  fi
  for policy in "$@"; do
    retry_iam iam attach-role-policy --role-name "$name" --policy-arn "$policy" || die "cannot attach $policy to $name"
  done
}

ensure_roles() {
  local p="arn:aws:iam::aws:policy" policy
  for policy in "$p/AmazonEKSClusterPolicy" "$p/AmazonEKSWorkerNodePolicy" "$p/AmazonEKS_CNI_Policy" \
      "$p/AmazonEC2ContainerRegistryPullOnly" "$p/AmazonEBSCSIDriverPolicyV2"; do
    aws iam get-policy --policy-arn "$policy" --query Policy.Arn --output text >/dev/null || die "policy $policy not found"
  done
  STARTED=1
  ensure_role "$CLUSTER_ROLE" eks.amazonaws.com '"sts:AssumeRole"' "$p/AmazonEKSClusterPolicy"
  ensure_role "$NODE_ROLE" ec2.amazonaws.com '"sts:AssumeRole"' \
    "$p/AmazonEKSWorkerNodePolicy" "$p/AmazonEKS_CNI_Policy" "$p/AmazonEC2ContainerRegistryPullOnly"
  ensure_role "$EBS_ROLE" pods.eks.amazonaws.com '["sts:AssumeRole","sts:TagSession"]' \
    "$p/AmazonEBSCSIDriverPolicyV2"
}

describe_cluster_status() {
  printf '%s\n' eks describe-cluster --name "$CLUSTER" --query cluster.status --output text
}

ensure_cluster() {
  local ip vpc subnets cidr vpc_config sg update_id
  ip=$(curl -fsS --max-time 20 https://checkip.amazonaws.com | tr -d '[:space:]') || die "cannot determine public IP"
  [[ "$ip" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || die "unexpected public IP: $ip"
  cidr="$ip/32"

  if ! exists $(describe_cluster_status); then
    vpc=$(aws ec2 describe-vpcs --filters Name=is-default,Values=true --query 'Vpcs[0].VpcId' --output text)
    case "$vpc" in vpc-*) ;; *) die "no default VPC" ;; esac
    subnets=$(aws ec2 describe-subnets --filters "Name=vpc-id,Values=$vpc" Name=default-for-az,Values=true \
      --query 'Subnets[].SubnetId' --output text | tr -s '[:space:]' ',' | sed 's/,$//')
    [ -n "$subnets" ] || die "no default subnets"
    vpc_config="subnetIds=$subnets,endpointPublicAccess=true,endpointPrivateAccess=true,publicAccessCidrs=$cidr"
    log "Creating cluster $CLUSTER (API access from $cidr only)"
    retry_iam eks create-cluster --name "$CLUSTER" --kubernetes-version "$K8S_VERSION" \
      --role-arn "$(role_arn "$CLUSTER_ROLE")" \
      --resources-vpc-config "$vpc_config" \
      --access-config authenticationMode=API,bootstrapClusterCreatorAdminPermissions=true \
      --upgrade-policy supportType=STANDARD \
      --tags "$TAG_KEY=$TAG_VALUE" || die "create-cluster failed"
  fi
  wait_active "cluster $CLUSTER" $(describe_cluster_status)

  awsq eks describe-cluster --name "$CLUSTER" --query cluster.resourcesVpcConfig.publicAccessCidrs --output text || die "$ERR"
  if [ "$OUT" != "$cidr" ]; then
    log "Public IP changed: restricting the API endpoint to $cidr"
    update_id=$(aws eks update-cluster-config --name "$CLUSTER" \
      --resources-vpc-config "endpointPublicAccess=true,endpointPrivateAccess=true,publicAccessCidrs=$cidr" \
      --query update.id --output text)
    wait_update "$update_id"
    wait_active "cluster $CLUSTER" $(describe_cluster_status)
  fi

  # EKS creates this security group itself, so it has to be tagged afterwards.
  sg=$(aws eks describe-cluster --name "$CLUSTER" --query cluster.resourcesVpcConfig.clusterSecurityGroupId --output text)
  aws ec2 create-tags --resources "$sg" --tags "Key=$TAG_KEY,Value=$TAG_VALUE" >/dev/null
}

# A launch template is the only way to tag the instances, root volumes and ENIs.
ensure_launch_template() {
  local tags data
  exists ec2 describe-launch-templates --launch-template-names "$NODEGROUP" \
    --query 'LaunchTemplates[0].LaunchTemplateName' --output text && return 0
  tags="\"Tags\":[{\"Key\":\"$TAG_KEY\",\"Value\":\"$TAG_VALUE\"}]"
  data="{\"BlockDeviceMappings\":[{\"DeviceName\":\"/dev/xvda\",\"Ebs\":{\"VolumeSize\":$DISK_GIB,\"VolumeType\":\"gp3\",\"DeleteOnTermination\":true}}],"
  data="$data\"MetadataOptions\":{\"HttpTokens\":\"required\",\"HttpPutResponseHopLimit\":2},"
  data="$data\"TagSpecifications\":[{\"ResourceType\":\"instance\",$tags},{\"ResourceType\":\"volume\",$tags},{\"ResourceType\":\"network-interface\",$tags}]}"
  log "Creating launch template $NODEGROUP"
  aws ec2 create-launch-template --launch-template-name "$NODEGROUP" --launch-template-data "$data" \
    --tag-specifications "ResourceType=launch-template,Tags=[{Key=$TAG_KEY,Value=$TAG_VALUE}]" >/dev/null
}

ensure_nodegroup() {
  local subnets rc=0 ON_FAIL=nodegroup_health
  awsq eks describe-nodegroup --cluster-name "$CLUSTER" --nodegroup-name "$NODEGROUP" \
    --query nodegroup.status --output text || rc=$?
  [ "$rc" -eq 1 ] && die "$ERR"
  if [ "$rc" -eq 0 ] && { [ "$OUT" = CREATE_FAILED ] || [ "$OUT" = DELETING ]; }; then
    log "Node group is $OUT: replacing it"
    nodegroup_health
    # It may vanish at any point here; "not found" is what we are after.
    rc=0
    awsq eks describe-nodegroup --cluster-name "$CLUSTER" --nodegroup-name "$NODEGROUP" \
      --query nodegroup.status --output text || rc=$?
    [ "$rc" -ne 1 ] || die "$ERR"
    if [ "$rc" -eq 0 ] && [ "$OUT" != DELETING ]; then
      rc=0
      awsq eks delete-nodegroup --cluster-name "$CLUSTER" --nodegroup-name "$NODEGROUP" || rc=$?
      [ "$rc" -ne 1 ] || die "$ERR"
    fi
    wait_deleted "node group" eks describe-nodegroup --cluster-name "$CLUSTER" --nodegroup-name "$NODEGROUP" \
      --query nodegroup.status --output text
    rc=2
  fi
  if [ "$rc" -eq 2 ]; then
    ensure_launch_template
    subnets=$(aws ec2 describe-subnets --filters Name=default-for-az,Values=true \
      --query 'Subnets[].SubnetId' --output text)
    log "Creating node group $NODEGROUP"
    # $subnets is intentionally split into one argument per subnet.
    # shellcheck disable=SC2086
    retry_iam eks create-nodegroup --cluster-name "$CLUSTER" --nodegroup-name "$NODEGROUP" \
      --node-role "$(role_arn "$NODE_ROLE")" --subnets $subnets \
      --instance-types "$INSTANCE_TYPE" --ami-type "$AMI_TYPE" \
      --scaling-config minSize=1,maxSize=2,desiredSize=2 \
      --launch-template "name=$NODEGROUP" \
      --tags "$TAG_KEY=$TAG_VALUE" || die "create-nodegroup failed"
  fi
  wait_active "node group $NODEGROUP" eks describe-nodegroup --cluster-name "$CLUSTER" \
    --nodegroup-name "$NODEGROUP" --query nodegroup.status --output text
}

# Sets OUT to the EBS CSI association ARN, or "" if none is listed.
ebs_association_arn() {
  awsq eks list-pod-identity-associations --cluster-name "$CLUSTER" --namespace kube-system \
    --service-account "$EBS_SA" --query 'associations[0].associationArn' --output text || return 1
  [ "$OUT" != None ] || OUT=""
}

ensure_addon() {
  local addon=$1 rc=0 existed=0 ON_FAIL=addon_health
  awsq eks describe-addon --cluster-name "$CLUSTER" --addon-name "$addon" \
    --query addon.status --output text || rc=$?
  [ "$rc" -eq 1 ] && die "$ERR"
  if [ "$rc" -eq 0 ] && { [ "$OUT" = CREATE_FAILED ] || [ "$OUT" = DELETING ]; }; then
    log "Add-on $addon is $OUT: replacing it"
    if [ "$OUT" = CREATE_FAILED ]; then
      addon_health
      aws eks delete-addon --cluster-name "$CLUSTER" --addon-name "$addon" >/dev/null
    fi
    wait_deleted "add-on $addon" eks describe-addon --cluster-name "$CLUSTER" --addon-name "$addon" \
      --query addon.status --output text
    rc=2
  fi
  [ "$rc" -ne 0 ] || existed=1
  if [ "$rc" -eq 2 ]; then
    log "Creating add-on $addon"
    set -- eks create-addon --cluster-name "$CLUSTER" --addon-name "$addon" \
      --resolve-conflicts OVERWRITE --tags "$TAG_KEY=$TAG_VALUE"
    if [ "$addon" = aws-ebs-csi-driver ]; then
      ebs_association_arn || die "$ERR"
      [ -n "$OUT" ] || set -- "$@" --pod-identity-associations "serviceAccount=$EBS_SA,roleArn=$(role_arn "$EBS_ROLE")"
    fi
    retry_iam "$@" || die "create-addon $addon failed"
  fi
  [ "$addon" != aws-ebs-csi-driver ] || ensure_ebs_association "$existed"
  wait_active "add-on $addon" eks describe-addon --cluster-name "$CLUSTER" --addon-name "$addon" \
    --query addon.status --output text
}

# A new add-on got its association from create-addon; only an add-on that was
# already there can be missing one.
ensure_ebs_association() {
  local existed=$1
  if ! ebs_association_arn; then
    [ "$existed" -eq 0 ] || die "$ERR"
    log "WARNING: cannot list pod identity associations, not tagging: $ERR"
    return 0
  fi
  if [ -n "$OUT" ]; then
    aws eks tag-resource --resource-arn "$OUT" --tags "$TAG_KEY=$TAG_VALUE" >/dev/null ||
      log "WARNING: could not tag the pod identity association $OUT"
  elif [ "$existed" -eq 1 ]; then
    retry_iam eks create-pod-identity-association --cluster-name "$CLUSTER" --namespace kube-system \
      --service-account "$EBS_SA" --role-arn "$(role_arn "$EBS_ROLE")" \
      --tags "$TAG_KEY=$TAG_VALUE" || die "cannot create the pod identity association"
  fi
}

# Start the node group and add-ons together; fail if any of them fails. A node
# group failure stops the add-on jobs, which could never become healthy.
ensure_compute_and_addons() {
  local addon job jobs pending pid failed=""
  ( trap - EXIT; ensure_nodegroup ) &
  PIDS="$!"
  jobs="$!:nodegroup"
  for addon in $ADDONS; do
    ( trap - EXIT; ensure_addon "$addon" ) &
    PIDS="$PIDS $!"
    jobs="$jobs $!:$addon"
  done
  while [ -n "$jobs" ]; do
    pending=""
    for job in $jobs; do
      pid=${job%%:*}
      if kill -0 "$pid" 2>/dev/null; then
        pending="$pending $job"
      elif ! wait "$pid"; then
        job=${job#*:}
        log "ERROR: $job failed"
        failed="$failed $job"
      fi
    done
    jobs=$pending
    case "$failed" in
      *" nodegroup"*)
        [ -z "$jobs" ] || log "Stopping the add-on jobs"
        for job in $jobs; do kill "${job%%:*}" 2>/dev/null || true; done
        break ;;
    esac
    [ -z "$jobs" ] || sleep "$JOB_POLL_SECONDS"
  done
  PIDS=""
  [ -z "$failed" ] || die "failed:$failed"
}

apply_storage_class() {
  local i=1
  aws eks update-kubeconfig --name "$CLUSTER" --kubeconfig "$EKS_KUBECONFIG" --alias "$CLUSTER" >/dev/null
  cat >"$TMPD/gp3.yaml" <<YAML
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: gp3
  annotations:
    storageclass.kubernetes.io/is-default-class: "true"
provisioner: ebs.csi.aws.com
volumeBindingMode: WaitForFirstConsumer
reclaimPolicy: Delete
parameters:
  type: gp3
  encrypted: "true"
  tagSpecification_1: "$TAG_KEY=$TAG_VALUE"
YAML
  until kubectl --kubeconfig "$EKS_KUBECONFIG" apply -f - <"$TMPD/gp3.yaml"; do
    [ "$i" -lt 6 ] || die "cannot apply the StorageClass"
    i=$((i + 1))
    sleep "$POLL_SECONDS"
  done
}

require_tools aws kubectl curl
check_kubeconfig_path
require_account
ensure_roles
ensure_cluster
ensure_compute_and_addons
apply_storage_class

log ""
log "Cluster $CLUSTER is ready and BILLING until you delete it."
log "  kubeconfig: $EKS_KUBECONFIG"
log "  delete:     $(printf '%q' "$SCRIPT_DIR/down.sh")"
