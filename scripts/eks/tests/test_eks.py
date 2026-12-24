#!/usr/bin/env python3
"""Behaviour tests for up.sh / down.sh with fake aws, kubectl, helm and curl."""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
UP = os.path.join(HERE, "..", "up.sh")
DOWN = os.path.join(HERE, "..", "down.sh")
ADDONS = ["eks-pod-identity-agent", "aws-ebs-csi-driver", "metrics-server"]
ROLES = ["electro-loadtest-cluster", "electro-loadtest-node", "electro-loadtest-ebs-csi"]
MUTATING = ("create-", "delete-", "update-cluster", "attach-", "detach-", "tag-", "remove-")


NAME = "electro-loadtest"
P = "arn:aws:iam::aws:policy/"
TAGS = [{"Key": "Project", "Value": NAME}]
LAUNCH_TEMPLATE = {
    "BlockDeviceMappings": [{"DeviceName": "/dev/xvda", "Ebs": {
        "VolumeSize": 20, "VolumeType": "gp3", "DeleteOnTermination": True}}],
    "MetadataOptions": {"HttpTokens": "required", "HttpPutResponseHopLimit": 2},
    "TagSpecifications": [{"ResourceType": r, "Tags": TAGS}
                          for r in ("instance", "volume", "network-interface")],
}


def throttled(count=999):
    return ["ThrottlingException", "Rate exceeded", count]


def volume(vid, status="available", **tags):
    return {"id": vid, "status": status, "tags": tags}


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        for tool in ("aws", "kubectl", "helm", "curl"):
            path = os.path.join(self.dir, tool)
            shutil.copy(os.path.join(HERE, "fake_cli.py"), path)
            os.chmod(path, 0o755)
        self.kubeconfig = os.path.join(self.dir, "kubeconfig")
        self.state = {
            "account": "071777935195", "roles": {}, "clusters": {}, "nodegroups": {},
            "addons": {}, "assoc": False, "lt": False, "volumes": [], "enis": [],
            "instances": [], "sgs": [], "elb": {}, "elbv2": {}, "trust": {}, "stuck": {},
            "hang": "", "assoc_invisible": False, "update_polls": 0,
            "update_result": "Successful",
            "pvs": False, "reachable": True, "fail": {}, "require_parallel": True,
        }

    def environment(self, **env):
        with open(os.path.join(self.dir, "state.json"), "w") as f:
            json.dump(self.state, f)
        open(os.path.join(self.dir, "calls.log"), "w").close()
        full = dict(os.environ, PATH=self.dir + ":" + os.environ["PATH"], FAKE_DIR=self.dir,
                    HOME=self.dir, EKS_KUBECONFIG=self.kubeconfig, POLL_SECONDS="0",
                    WAIT_TRIES="30", IAM_TRIES="5", SETTLE_TRIES="3", JOB_POLL_SECONDS="0.1")
        full.update(env)
        return full

    def run_script(self, script, **env):
        full = self.environment(**env)
        result = subprocess.run(["/bin/bash", script], env=full, capture_output=True,
                                text=True, timeout=90)
        self.load()
        result.output = result.stdout + result.stderr
        return result

    def interrupt(self, script, hang):
        """Ctrl-C (SIGINT to the process group) while the script is inside `hang`."""
        self.state["hang"] = hang
        proc = subprocess.Popen(
            ["/bin/bash", script], env=self.environment(), text=True, start_new_session=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        marker = os.path.join(self.dir, "hanging")
        deadline = time.time() + 60
        while not os.path.exists(marker):
            self.assertLess(time.time(), deadline, "never reached " + hang)
            time.sleep(0.05)
        os.killpg(proc.pid, signal.SIGINT)
        output = proc.communicate(timeout=60)[0]
        return proc.returncode, output

    def load(self):
        with open(os.path.join(self.dir, "state.json")) as f:
            self.state = json.load(f)
        with open(os.path.join(self.dir, "calls.log")) as f:
            self.argv = [json.loads(line) for line in f]
        self.calls = [" ".join(a) for a in self.argv]

    def ok(self, result):
        self.assertEqual(result.returncode, 0, result.output)

    def arg(self, call_prefix, option):
        for argv in self.argv:
            if " ".join(argv).startswith(call_prefix):
                return argv[argv.index(option) + 1]
        self.fail("no call " + call_prefix)

    def failed(self, result):
        self.assertNotEqual(result.returncode, 0, result.output)

    def find(self, text):
        return [c for c in self.calls if text in c]

    def index(self, text):
        for i, call in enumerate(self.calls):
            if text in call:
                return i
        self.fail("no call containing %r in:\n%s" % (text, "\n".join(self.calls)))

    def mutations(self):
        return [c for c in self.calls
                if c.startswith("aws ") and c.split()[2].startswith(MUTATING)]


class UpTests(Base):
    def test_refuses_other_account(self):
        self.state["account"] = "111111111111"
        self.failed(self.run_script(UP))
        self.assertEqual(self.mutations(), [])

    def test_requires_separate_kubeconfig(self):
        for value in ("", os.path.join(self.dir, ".kube", "config"),
                      self.dir + "/.kube/../.kube/config"):
            os.makedirs(os.path.join(self.dir, ".kube"), exist_ok=True)
            self.failed(self.run_script(UP, EKS_KUBECONFIG=value))
            self.assertEqual(self.mutations(), [], value)

    def test_fresh_create(self):
        result = self.run_script(UP)
        self.ok(result)
        self.assertEqual(sorted(self.state["roles"]), sorted(ROLES))
        self.assertEqual(len(self.state["roles"]["electro-loadtest-node"]), 3)
        cluster = self.find("eks create-cluster")[0]
        for part in ("--kubernetes-version 1.36", "publicAccessCidrs=203.0.113.7/32",
                     "endpointPrivateAccess=true", "authenticationMode=API",
                     "bootstrapClusterCreatorAdminPermissions=true", "supportType=STANDARD",
                     "Project=electro-loadtest"):
            self.assertIn(part, cluster)
        nodegroup = self.find("eks create-nodegroup")[0]
        for part in ("m7i-flex.large", "minSize=1,maxSize=2,desiredSize=2",
                     "AL2023_x86_64_STANDARD", "Project=electro-loadtest"):
            self.assertIn(part, nodegroup)
        self.assertIn('"VolumeSize":20', self.find("ec2 create-launch-template")[0])
        self.assertEqual(sorted(self.state["addons"]), sorted(ADDONS))
        self.assertIn("ebs-csi-controller-sa", self.find("--addon-name aws-ebs-csi-driver")[0]
                      + "".join(self.find("--pod-identity-associations")))
        with open(os.path.join(self.dir, "applied.yaml")) as f:
            applied = f.read()
        for part in ("ebs.csi.aws.com", "WaitForFirstConsumer", "reclaimPolicy: Delete",
                     'encrypted: "true"', "is-default-class", "Project=electro-loadtest"):
            self.assertIn(part, applied)
        for call in self.find("kubectl "):
            self.assertIn("--kubeconfig " + os.path.realpath(self.kubeconfig), call)

    def test_rerun_creates_nothing(self):
        self.ok(self.run_script(UP))
        self.ok(self.run_script(UP))
        self.assertEqual([c for c in self.mutations() if " create-tags " not in c
                          and " tag-resource " not in c and " attach-role-policy " not in c], [])

    def test_retries_iam_propagation(self):
        self.state["fail"]["eks create-cluster"] = [
            "InvalidParameterException", "Role could not be assumed", 2]
        self.ok(self.run_script(UP))
        self.assertEqual(len(self.find("eks create-cluster")), 3)

    def test_iam_retry_is_bounded(self):
        self.state["fail"]["eks create-cluster"] = [
            "InvalidParameterException", "Role could not be assumed", 99]
        self.failed(self.run_script(UP))
        self.assertEqual(len(self.find("eks create-cluster")), 5)

    def test_background_failure_propagates(self):
        self.state["require_parallel"] = False
        self.state["fail"]["eks create-addon metrics-server"] = ["AccessDeniedException", "no", 9]
        result = self.run_script(UP)
        self.failed(result)
        self.assertIn("may still be billing", result.output)
        self.assertIn("down.sh", result.output)
        self.assertEqual([c for c in self.mutations() if " delete-" in c], [])

    def test_recreates_failed_nodegroup(self):
        self.ok(self.run_script(UP))
        self.state["nodegroups"]["electro-loadtest-nodes"]["status"] = "CREATE_FAILED"
        self.ok(self.run_script(UP))
        self.assertLess(self.index("eks delete-nodegroup"), self.index("eks create-nodegroup"))


    def test_exact_arguments(self):
        self.ok(self.run_script(UP))
        self.assertEqual(json.loads(self.arg("aws ec2 create-launch-template",
                                             "--launch-template-data")), LAUNCH_TEMPLATE)
        self.assertEqual(self.arg("aws eks create-nodegroup", "--launch-template"),
                         "name=electro-loadtest-nodes")
        self.assertIn("--subnets subnet-a subnet-b subnet-c --instance-types",
                      self.find("eks create-nodegroup")[0])
        self.assertEqual(
            self.arg("aws eks create-cluster", "--resources-vpc-config"),
            "subnetIds=subnet-a,subnet-b,subnet-c,endpointPublicAccess=true,"
            "endpointPrivateAccess=true,publicAccessCidrs=203.0.113.7/32")
        expected = {
            "cluster": ("eks.amazonaws.com", "sts:AssumeRole"),
            "node": ("ec2.amazonaws.com", "sts:AssumeRole"),
            "ebs-csi": ("pods.eks.amazonaws.com", ["sts:AssumeRole", "sts:TagSession"]),
        }
        for suffix, (principal, actions) in expected.items():
            self.assertEqual(self.state["trust"][NAME + "-" + suffix]["Statement"], [{
                "Effect": "Allow", "Principal": {"Service": principal}, "Action": actions}])
        self.assertEqual(self.state["roles"][NAME + "-ebs-csi"],
                         [P + "AmazonEBSCSIDriverPolicyV2"])

    def test_ip_change_updates_endpoint_and_follows_the_update(self):
        self.ok(self.run_script(UP))
        self.state["clusters"][NAME]["cidr"] = "198.51.100.1/32"
        self.ok(self.run_script(UP))
        self.assertIn("publicAccessCidrs=203.0.113.7/32",
                      self.find("eks update-cluster-config")[0])
        self.assertEqual(len(self.find("describe-update")), 2)
        self.assertIn("--update-id upd-1", self.find("describe-update")[0])

    def test_failed_endpoint_update_fails(self):
        self.ok(self.run_script(UP))
        self.state["clusters"][NAME]["cidr"] = "198.51.100.1/32"
        self.state["update_result"] = "Failed"
        self.failed(self.run_script(UP))

    def test_degraded_is_not_active_and_health_is_printed(self):
        self.state["stuck"] = {"metrics-server": "DEGRADED"}
        result = self.run_script(UP)
        self.failed(result)
        self.assertIn("timed out", result.output)
        self.assertIn("HEALTH-metrics-server", result.output)

    def test_failed_addon_prints_health(self):
        self.state["stuck"] = {"metrics-server": "CREATE_FAILED"}
        result = self.run_script(UP)
        self.failed(result)
        self.assertIn("HEALTH-metrics-server", result.output)

    def test_nodegroup_failure_stops_addon_jobs_at_once(self):
        self.state["stuck"] = {NAME + "-nodes": "CREATE_FAILED"}
        self.state["stuck"].update({addon: "CREATING" for addon in ADDONS})
        started = time.time()
        result = self.run_script(UP, WAIT_TRIES="100000")
        self.failed(result)
        self.assertLess(time.time() - started, 60)
        self.assertIn("HEALTH-" + NAME + "-nodes", result.output)

    def test_nodegroup_failure_leaves_no_addon_job_running(self):
        self.state["stuck"] = {NAME + "-nodes": "CREATE_FAILED"}
        self.state["stuck"].update({addon: "CREATING" for addon in ADDONS})
        with open(os.path.join(self.dir, "state.json"), "w") as f:
            json.dump(self.state, f)
        # Output goes to a file so that wait() returns when up.sh itself exits.
        with open(os.path.join(self.dir, "out"), "w") as out:
            proc = subprocess.Popen(
                ["/bin/bash", UP], stdout=out, stderr=out, start_new_session=True,
                env=self.environment(WAIT_TRIES="100000", POLL_SECONDS="3"))
            self.assertNotEqual(proc.wait(timeout=60), 0)
        # A killed job may leave its current sleep behind (3s); a live one keeps polling
        # for 12s or more.
        deadline = time.time() + 7
        while True:
            try:
                os.killpg(proc.pid, 0)
            except ProcessLookupError:
                return
            if time.time() > deadline:
                os.killpg(proc.pid, signal.SIGKILL)
                self.fail("add-on jobs were still running after up.sh exited")
            time.sleep(0.1)

    def test_nodegroup_that_vanishes_while_being_replaced(self):
        self.ok(self.run_script(UP))
        self.state["nodegroups"][NAME + "-nodes"] = {"status": "DELETING", "polls": 1}
        self.ok(self.run_script(UP))
        self.assertEqual(len(self.find("eks create-nodegroup")), 1)

    def test_nodegroup_timeout_prints_health(self):
        self.state["stuck"] = {NAME + "-nodes": "CREATING"}
        result = self.run_script(UP)
        self.failed(result)
        self.assertIn("HEALTH-" + NAME + "-nodes", result.output)

    def test_no_association_fallback_for_a_new_addon(self):
        self.state["assoc_invisible"] = True
        self.ok(self.run_script(UP))
        self.assertEqual(self.find("create-pod-identity-association"), [])

    def test_existing_addon_gets_a_missing_association(self):
        self.ok(self.run_script(UP))
        self.state["assoc"] = False
        self.ok(self.run_script(UP))
        self.assertEqual(len(self.find("create-pod-identity-association")), 1)

    def test_tagging_the_association_is_not_fatal(self):
        self.state["fail"]["eks tag-resource"] = ["AccessDeniedException", "no", 9]
        result = self.run_script(UP)
        self.ok(result)
        self.assertIn("WARNING", result.output)

    def test_throttled_lookup_is_not_not_found(self):
        self.state["fail"]["eks describe-cluster"] = throttled()
        self.failed(self.run_script(UP))
        self.assertEqual(self.find("eks create-cluster"), [])

    def test_ctrl_c_warns_about_billing(self):
        code, output = self.interrupt(UP, "eks describe-cluster")
        self.assertEqual(code, 130, output)
        self.assertIn("may still be billing", output)
        self.assertIn("down.sh", output)


class DownTests(Base):
    def populate(self):
        self.ok(self.run_script(UP))
        self.state["pvs"] = True

    def test_refuses_other_account(self):
        self.state["account"] = "111111111111"
        self.failed(self.run_script(DOWN))
        self.assertEqual(self.mutations(), [])
        self.assertEqual(self.find("helm"), [])

    def test_nothing_to_delete(self):
        self.ok(self.run_script(DOWN))
        self.assertEqual(self.find("helm"), [])

    def test_full_teardown_order(self):
        self.populate()
        result = self.run_script(DOWN)
        self.ok(result)
        order = [self.index(t) for t in (
            "uninstall my-app", "delete namespace my-app", "eks delete-addon",
            "eks delete-nodegroup", "eks delete-cluster", "iam detach-role-policy",
            "iam delete-role")]
        self.assertEqual(order, sorted(order))
        self.index("delete namespace loadtest")
        for key in ("roles", "clusters", "nodegroups", "addons"):
            self.assertEqual(self.state[key], {}, key)
        self.assertFalse(self.state["lt"])
        for call in self.find("kubectl ") + self.find("helm "):
            self.assertIn("--kubeconfig", call)
            self.assertNotIn(".kube/config", call)

    def test_deletes_only_available_owned_volumes(self):
        self.state["volumes"] = [
            volume("vol-owned", **{"kubernetes.io/cluster/electro-loadtest": "owned"}),
            volume("vol-csi", **{"ebs.csi.aws.com/cluster-name": "electro-loadtest"}),
            volume("vol-project", Project="electro-loadtest"),
            volume("vol-busy", "in-use", Project="electro-loadtest"),
            volume("vol-other", **{"ebs.csi.aws.com/cluster": "true"}),
            volume("vol-untagged"),
        ]
        result = self.run_script(DOWN)
        self.failed(result)  # vol-busy remains
        self.assertIn("vol-busy", result.output)
        self.assertEqual(sorted(v["id"] for v in self.state["volumes"]),
                         ["vol-busy", "vol-other", "vol-untagged"])

    def test_other_errors_are_reported_and_cluster_roles_kept(self):
        self.populate()
        self.state["fail"]["eks delete-nodegroup"] = ["AccessDeniedException", "denied", 9]
        result = self.run_script(DOWN)
        self.failed(result)
        self.assertIn("AccessDeniedException", result.output)
        self.index("eks delete-cluster")
        self.assertEqual(self.find("iam delete-role"), [])

    def test_unreachable_cluster_still_deleted(self):
        self.populate()
        self.state["reachable"] = False
        result = self.run_script(DOWN)
        self.ok(result)
        self.assertIn("unreachable", result.output)
        self.assertEqual(self.state["clusters"], {})
        self.assertEqual(self.find("helm"), [])

    def test_helm_release_missing_is_fine_other_helm_error_is_not(self):
        self.populate()
        self.state["fail"]["helm uninstall"] = ["x", "uninstall: Release not loaded: my-app: release: not found", 1]
        self.ok(self.run_script(DOWN))
        self.populate()
        self.state["fail"]["helm uninstall"] = ["x", "forbidden", 1]
        self.failed(self.run_script(DOWN))
        self.assertEqual(self.state["clusters"], {})

    def left_over(self, key, item, expected):
        self.state[key] = item
        result = self.run_script(DOWN)
        self.failed(result)
        self.assertIn(expected, result.output)
        return result

    def test_leftover_instances_are_detected(self):
        for n, tags in enumerate(({"eks:cluster-name": NAME}, {"Project": NAME},
                                  {"kubernetes.io/cluster/" + NAME: "owned"})):
            self.left_over("instances", [{"id": "i-%d" % n, "tags": tags}], "instance:i-%d" % n)

    def test_leftover_network_interfaces_get_a_manual_command(self):
        for n, item in enumerate((
                {"tags": {"cluster.k8s.amazonaws.com/name": NAME}}, {"tags": {"Project": NAME}},
                {"tags": {"kubernetes.io/cluster/" + NAME: "owned"}},
                {"description": "Amazon EKS " + NAME})):
            item["id"] = "eni-%d" % n
            result = self.left_over("enis", [item], "network-interface:eni-%d" % n)
            self.assertIn("aws ec2 delete-network-interface --region eu-central-1 "
                          "--network-interface-id eni-%d" % n, result.output)
        self.assertEqual(self.find("delete-network-interface"), [])

    def test_leftover_security_group_gets_a_manual_command(self):
        result = self.left_over(
            "sgs", [{"id": "sg-9", "tags": {"aws:eks:cluster-name": NAME}}], "security-group:sg-9")
        self.assertIn("aws ec2 delete-security-group --region eu-central-1 --group-id sg-9",
                      result.output)
        self.assertEqual(self.find("delete-security-group"), [])

    def test_leftover_load_balancers_are_detected(self):
        for kind in ("elb", "elbv2"):
            for n, tags in enumerate(({"kubernetes.io/cluster/" + NAME: "owned"},
                                      {"elbv2.k8s.aws/cluster": NAME}, {"Project": NAME})):
                lb = "%s-lb%d" % (kind, n)
                self.state.update(elb={}, elbv2={})
                self.left_over(kind, {lb: {"tags": tags}}, "load-balancer:" + lb)

    def test_unrelated_resources_are_ignored(self):
        self.state["instances"] = [{"id": "i-x", "tags": {"Project": "other"}}]
        self.state["elbv2"] = {"lb-x": {"tags": {"Project": "other"}}}
        self.ok(self.run_script(DOWN))

    def test_rerun_with_nodegroup_deleting(self):
        self.ok(self.run_script(UP))
        self.state["nodegroups"][NAME + "-nodes"] = {"status": "DELETING"}
        self.state["addons"] = {}
        self.ok(self.run_script(DOWN))
        self.assertEqual(self.find("eks delete-nodegroup"), [])
        self.assertEqual(len(self.find("eks delete-cluster")), 1)
        self.assertEqual(self.state["clusters"], {})

    def test_rerun_with_cluster_deleting(self):
        self.ok(self.run_script(UP))
        self.state.update(nodegroups={}, addons={})
        self.state["clusters"][NAME]["status"] = "DELETING"
        self.ok(self.run_script(DOWN))
        self.assertEqual(self.find("eks delete-cluster"), [])
        self.assertEqual(self.find("helm"), [])
        self.assertEqual(self.state["roles"], {})

    def test_a_few_failed_lookups_are_tolerated(self):
        self.populate()
        self.state["fail"]["eks describe-cluster"] = throttled(4)
        self.ok(self.run_script(DOWN))
        self.assertEqual(self.state["clusters"], {})

    def test_persistent_throttling_is_not_not_found(self):
        self.populate()
        self.state["fail"]["eks describe-cluster"] = throttled()
        self.failed(self.run_script(DOWN))
        self.assertEqual(self.find("eks delete-"), [])
        self.assertEqual(self.find("iam delete-role"), [])

    def test_timeout_while_waiting_is_not_deleted(self):
        self.populate()
        self.state["fail"]["deleting eks describe-cluster"] = [
            "RequestTimeout", "Connect timeout on endpoint URL", 999]
        self.failed(self.run_script(DOWN))
        self.assertEqual(self.find("iam delete-role"), [])

    def test_delete_rejected_while_busy_is_retried(self):
        self.populate()
        self.state["fail"]["eks delete-nodegroup"] = ["ResourceInUseException", "busy", 3]
        self.state["fail"]["eks delete-addon metrics-server"] = ["InvalidRequestException", "busy", 2]
        self.ok(self.run_script(DOWN))
        self.assertEqual(len(self.find("eks delete-nodegroup")), 4)
        self.assertEqual(self.state["clusters"], {})

    def test_delete_retry_is_bounded(self):
        self.populate()
        self.state["fail"]["eks delete-nodegroup"] = ["ResourceInUseException", "busy", 999]
        self.failed(self.run_script(DOWN, WAIT_TRIES="4"))
        self.assertEqual(len(self.find("eks delete-nodegroup")), 4)

    def test_cluster_delete_retried_while_another_operation_runs(self):
        self.populate()
        self.state["fail"]["eks delete-cluster"] = [
            "ResourceInUseException", "Cluster has an update in progress", 3]
        result = self.run_script(DOWN)
        self.ok(result)
        self.assertEqual(len(self.find("eks delete-cluster")), 4)
        self.assertEqual(result.output.count("Cluster has an update in progress"), 3)

    def test_cluster_delete_not_retried_with_nodegroups_attached(self):
        self.populate()
        self.state["fail"]["eks delete-cluster"] = [
            "ResourceInUseException", "Cluster has nodegroups attached", 999]
        self.failed(self.run_script(DOWN))
        self.assertEqual(len(self.find("eks delete-cluster")), 1)

    def test_stuck_addon_does_not_delay_the_rest(self):
        self.populate()
        self.state["fail"]["eks delete-addon metrics-server"] = [
            "ResourceInUseException", "addon update in progress", 999]
        result = self.run_script(DOWN)
        self.ok(result)
        attempts = [c for c in self.find("eks delete-addon") if "metrics-server" in c]
        self.assertEqual(len(attempts), 5)
        self.assertIn("addon update in progress", result.output)
        self.assertIn("WARNING", result.output)
        self.assertEqual(self.state["clusters"], {})

    def test_ctrl_c_warns_about_billing(self):
        code, output = self.interrupt(DOWN, "eks describe-cluster")
        self.assertEqual(code, 130, output)
        self.assertIn("may still be billing", output)
        self.assertIn("down.sh", output)

    def test_verification_call_error_is_not_clean(self):
        self.state["fail"]["logs describe-log-groups"] = ["AccessDeniedException", "denied", 99]
        self.failed(self.run_script(DOWN))


def run_parallel():
    """Each test has its own temp dir and fake state, so they can run side by side."""
    loader = unittest.defaultTestLoader
    tests = [t for suite in loader.loadTestsFromModule(sys.modules[__name__]) for t in suite]

    def run(test):
        result = unittest.TestResult()
        test.run(result)
        return test, result

    started = time.time()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(run, tests))
    bad = 0
    for test, result in results:
        for _, trace in result.failures + result.errors:
            bad += 1
            print("FAIL: %s\n%s" % (test.id(), trace))
        if result.skipped:
            bad += 1
            print("SKIPPED: " + test.id())
    print("Ran %d tests in %.1fs: %s" % (len(tests), time.time() - started,
                                         "%d FAILED" % bad if bad else "OK"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(run_parallel())
