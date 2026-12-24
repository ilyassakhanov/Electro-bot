#!/usr/bin/env python3
"""Fake aws / kubectl / helm / curl, chosen by the name it is invoked as.

State lives in $FAKE_DIR/state.json; every call is appended to $FAKE_DIR/calls.log.
"""
import fcntl
import json
import os
import signal
import sys
import time

DIR = os.environ["FAKE_DIR"]
TOOL = os.path.basename(sys.argv[0])
ARGS = sys.argv[1:]
CLUSTER = "electro-loadtest"


def opt(name, default=None):
    return ARGS[ARGS.index(name) + 1] if name in ARGS else default


def err(code, message="boom"):
    sys.stderr.write("An error occurred (%s) when calling the Op operation: %s\n" % (code, message))
    sys.exit(254)


def injected(state, key):
    """state["fail"][key] = [code, message, remaining_count]"""
    failure = state["fail"].get(key)
    if failure and failure[2] > 0:
        failure[2] -= 1
        save(state)
        err(failure[0], failure[1])


def save(state):
    tmp = os.path.join(DIR, "state.tmp")
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, os.path.join(DIR, "state.json"))


def poll(state, kind, key, ready=True):
    """Advance a CREATING/DELETING resource on each describe; return its status."""
    resources = state[kind]
    res = resources.get(key)
    if res is None:
        err("ResourceNotFoundException", key)
    if res["status"] == "DELETING":
        res["polls"] = res.get("polls", 2) - 1
        if res["polls"] < 0:
            del resources[key]
            save(state)
            err("ResourceNotFoundException", key)
        return "DELETING"
    if key in state["stuck"]:
        return state["stuck"][key]
    if res["status"] in ("CREATING", "UPDATING") and ready:
        res["status"] = "ACTIVE"
        return "CREATING"
    return res["status"]


def matches(item, filters):
    for flt in filters:
        name, value = flt[len("Name="):].split(",Values=")
        if name.startswith("tag:"):
            actual = item.get("tags", {}).get(name[len("tag:"):])
        elif name == "instance-state-name":
            actual = item.get("state", "running")
        else:
            actual = item.get(name)
        if actual not in value.split(","):
            return False
    return True


def filtered(items):
    filters = ARGS[ARGS.index("--filters") + 1:ARGS.index("--query")]
    return "\t".join(i["id"] for i in items if matches(i, filters))


def tagged(lb, query):
    """Stand-in for the JMESPath tag test in down.sh."""
    for key, value in lb["tags"].items():
        if "Key=='%s'" % key not in query:
            continue
        rest = query.split("Key=='%s'" % key)[1].split("||")[0]
        if "Value==" not in rest or "Value=='%s'" % value in rest:
            return True
    return False


def aws(state):
    service, op = ARGS[0], ARGS[1]
    key = "%s %s" % (service, op)
    name = opt("--addon-name") or opt("--role-name") or opt("--nodegroup-name")
    cluster_now = state["clusters"].get(CLUSTER)
    if cluster_now and cluster_now["status"] == "DELETING":
        injected(state, "deleting " + key)
    injected(state, key)
    if name:
        injected(state, "%s %s" % (key, name))
    query = opt("--query", "")

    if key == "sts get-caller-identity":
        print(state["account"])
    elif key == "iam get-role":
        if name not in state["roles"]:
            err("NoSuchEntity", name)
        print(name)
    elif key == "iam create-role":
        state["roles"][name] = []
        state["trust"][name] = json.loads(opt("--assume-role-policy-document"))
    elif key == "iam get-policy":
        print(opt("--policy-arn"))
    elif key == "iam attach-role-policy":
        if opt("--policy-arn") not in state["roles"][name]:
            state["roles"][name].append(opt("--policy-arn"))
    elif key == "iam list-attached-role-policies":
        if name not in state["roles"]:
            err("NoSuchEntity", name)
        print("\t".join(state["roles"][name]))
    elif key == "iam detach-role-policy":
        state["roles"][name].remove(opt("--policy-arn"))
    elif key == "iam list-instance-profiles-for-role":
        print("")
    elif key == "iam delete-role":
        if state["roles"].get(name):
            err("DeleteConflict", "policies attached")
        if state["roles"].pop(name, None) is None:
            err("NoSuchEntity", name)
    elif key == "ec2 describe-vpcs":
        print("vpc-1")
    elif key == "ec2 describe-subnets":
        print("subnet-a\tsubnet-b\tsubnet-c")
    elif key == "eks create-cluster":
        if not opt("--resources-vpc-config").startswith(
                "subnetIds=subnet-a,subnet-b,subnet-c,endpoint"):
            err("InvalidParameterException", "bad subnet list")
        state["clusters"][CLUSTER] = {"status": "CREATING", "cidr": "203.0.113.7/32"}
    elif key == "eks describe-cluster":
        cluster = state["clusters"].get(CLUSTER)
        if cluster is None:
            err("ResourceNotFoundException", CLUSTER)
        if "publicAccessCidrs" in query:
            print(cluster["cidr"])
        elif "clusterSecurityGroupId" in query:
            print("sg-1")
        elif query == "cluster.name":
            print(CLUSTER)
        else:
            print(poll(state, "clusters", CLUSTER))
    elif key == "eks update-cluster-config":
        state["clusters"][CLUSTER].update(status="UPDATING", cidr="203.0.113.7/32")
        state["update_polls"] = 2
        print("upd-1")
    elif key == "eks describe-update":
        if opt("--update-id") != "upd-1":
            err("ResourceNotFoundException", "update")
        state["update_polls"] -= 1
        if state["update_polls"] > 0:
            print("InProgress")
        else:
            state["clusters"][CLUSTER]["status"] = "ACTIVE"
            print(state["update_result"])
    elif key == "eks delete-cluster":
        if state["nodegroups"]:
            err("ResourceInUseException", "Cluster has nodegroups attached")
        state["clusters"][CLUSTER]["status"] = "DELETING"
        state["addons"] = {}
        state["assoc"] = False
    elif key == "eks update-kubeconfig":
        with open(opt("--kubeconfig"), "w") as f:
            f.write("fake\n")
    elif key == "eks create-nodegroup":
        subnets = ARGS[ARGS.index("--subnets") + 1:ARGS.index("--instance-types")]
        if subnets != ["subnet-a", "subnet-b", "subnet-c"]:
            err("InvalidParameterException", "bad subnet list")
        state["nodegroups"][name] = {"status": "CREATING"}
    elif key == "eks describe-nodegroup":
        # Becomes ACTIVE only once every add-on was requested: proves parallel start.
        ready = len(state["addons"]) == 3 or not state["require_parallel"]
        if "health" in query:
            print("HEALTH-%s" % name)
        else:
            print(poll(state, "nodegroups", name, ready))
    elif key == "eks delete-nodegroup":
        state["nodegroups"][name]["status"] = "DELETING"
    elif key == "eks create-addon":
        state["addons"][name] = {"status": "CREATING"}
        if opt("--pod-identity-associations"):
            state["assoc"] = True
    elif key == "eks describe-addon":
        if "health" in query:
            print("HEALTH-%s" % name)
        else:
            print(poll(state, "addons", name, bool(state["nodegroups"])))
    elif key == "eks delete-addon":
        if name not in state["addons"]:
            err("ResourceNotFoundException", name)
        state["addons"][name]["status"] = "DELETING"
    elif key == "eks list-pod-identity-associations":
        visible = state["assoc"] and not state["assoc_invisible"]
        print("arn:assoc" if visible else "None")
    elif key == "eks create-pod-identity-association":
        state["assoc"] = True
    elif key == "eks tag-resource" or key == "ec2 create-tags":
        pass
    elif key == "ec2 describe-launch-templates":
        if not state["lt"]:
            err("InvalidLaunchTemplateName.NotFoundException", "no template")
        print(CLUSTER + "-nodes")
    elif key == "ec2 create-launch-template":
        state["lt"] = True
    elif key == "ec2 delete-launch-template":
        if not state["lt"]:
            err("InvalidLaunchTemplateName.NotFoundException", "no template")
        state["lt"] = False
    elif key == "ec2 describe-volumes":
        print(filtered(state["volumes"]))
    elif key == "ec2 delete-volume":
        state["volumes"] = [v for v in state["volumes"] if v["id"] != opt("--volume-id")]
    elif key == "ec2 describe-network-interfaces":
        print(filtered(state["enis"]))
    elif key == "ec2 describe-instances":
        print(filtered(state["instances"]))
    elif key == "ec2 describe-security-groups":
        print(filtered(state["sgs"]))
    elif key == "elbv2 describe-load-balancers":
        print("\t".join(sorted(state["elbv2"])))
    elif key == "elb describe-load-balancers":
        print("\t".join(sorted(state["elb"])))
    elif key in ("elbv2 describe-tags", "elb describe-tags"):
        lb = opt("--resource-arns") or opt("--load-balancer-names")
        print(lb if tagged(state[service][lb], query) else "")
    elif key == "logs describe-log-groups":
        print("")
    else:
        err("FakeUnknownCommand", key)


def main():
    with open(os.path.join(DIR, "calls.log"), "a") as f:
        f.write(json.dumps([TOOL] + ARGS) + "\n")
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    if TOOL == "curl":
        print("203.0.113.7")
        return
    with open(os.path.join(DIR, "state.json")) as f:
        hang = json.load(f)["hang"]
    if hang and " ".join(ARGS[:2]) == hang:
        open(os.path.join(DIR, "hanging"), "w").close()
        time.sleep(30)
    with open(os.path.join(DIR, "lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with open(os.path.join(DIR, "state.json")) as f:
            state = json.load(f)
        try:
            if TOOL == "aws":
                aws(state)
            elif TOOL == "kubectl":
                if not state["reachable"]:
                    sys.exit("Unable to connect to the server: i/o timeout")
                injected(state, "kubectl " + next(a for a in ARGS if a in ("apply", "get", "delete")))
                if "pv" in ARGS and state["pvs"]:
                    print("pv-1 my-app")
                    state["pvs"] = False
                if "apply" in ARGS:
                    with open(os.path.join(DIR, "applied.yaml"), "w") as f:
                        f.write(sys.stdin.read())
            elif TOOL == "helm":
                injected(state, "helm uninstall")
        finally:
            save(state)


main()
