"""End-to-end check that durable sandboxes survive stop/start, migration,
Spot interruption, and abrupt node loss with their running process intact.

The flow drives the real MCP tools as one tenant from a temporary clone of the
app Pod (never a serving replica), with billing disabled so the run needs no
compute credit and is not metered.
A ticker process in the sandbox appends "pid seq unix-time" to the workspace
twice a second; each scenario then checks that the same PID is still writing,
how long it was frozen, and which node it now runs on.

Scenarios ``spot`` and ``terminate`` inject real EC2 faults and only run with
``--allow-ec2-faults``. They refuse to touch a node that hosts any other
sandbox. ``terminate`` restores the newest durable checkpoint, so the ticker's
memory (and the workspace snapshot taken with it) rewinds to that point.

Requires kubectl and AWS credentials for the cluster. Example:

    python scripts/verify_recovery.py --subject <cognito-sub> \\
        --issuer https://cognito-idp.us-east-1.amazonaws.com/<pool-id> \\
        --scenarios stop-start,migrate,spot,terminate --allow-ec2-faults
"""

from __future__ import annotations

import argparse
import json
import secrets
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Any

import boto3

# Runs inside the app Pod: calls one tool as the given identity and prints the
# result between markers. Billing off keeps test traffic out of the meter.
HARNESS = r'''
import asyncio, inspect, json, os, sys
os.environ["GVISOR_APP_BILLING_ENABLED"] = "false"
from gvisor_chatgpt_app import server
from mcp.server.auth.provider import AccessToken
# Background reconcilers belong to the serving process, not this one-shot call.
server._bootstrap_neutral_pool = lambda *a, **k: None
server._start_neutral_pool_reconciler = lambda *a, **k: None
server._start_legacy_gateway_reaper = lambda *a, **k: None
subject, issuer, name, raw = sys.argv[1:5]
token = AccessToken(token="verify-recovery", client_id="verify-recovery",
    scopes=[server._read_scope(), server._write_scope()], expires_at=None,
    subject=subject, claims={"iss": issuer})
server.get_access_token = lambda: token
app = server.create_app()
if name == "--storage":
    args = json.loads(raw)
    result = server._ensure_user_storage(args["storage"], int(args["size_gib"]))
else:
    result = app._tool_manager.get_tool(name).fn(**json.loads(raw))
    if inspect.isawaitable(result):
        result = asyncio.run(result)
print("<<<RESULT>>>" + json.dumps(result, default=str))
'''

TICKER = """import os, time
seq = 0
with open("/workspace/tick.log", "a", buffering=1) as out:
    while True:
        seq += 1
        out.write(f"{os.getpid()} {seq} {time.time():.2f}\\n")
        time.sleep(0.5)
"""

PROBE = """import json, time
rows = [line.split() for line in open("/workspace/tick.log") if line.strip()]
pids, gaps, rewinds = [], [], 0
for a, b in zip(rows, rows[1:]):
    gaps.append(float(b[2]) - float(a[2]))
    rewinds += int(b[1]) <= int(a[1]) and a[0] == b[0]
for row in rows:
    if row[0] not in pids:
        pids.append(row[0])
print(json.dumps({"pids": pids, "lines": len(rows), "last": rows[-1], "now": time.time(),
                  "max_gap": max(gaps or [0]), "rewinds": rewinds}))
"""

GROUP, VERSION, PLURAL = "sandbox.gvisor.dev", "v1alpha1", "sandboxcheckpoints"


@dataclass
class Result:
    scenario: str
    passed: bool
    seconds: float
    detail: str


@dataclass
class Run:
    args: argparse.Namespace
    name: str
    namespace: str = ""
    deployment: str = ""
    results: list[Result] = field(default_factory=list)
    cordoned: set[str] = field(default_factory=set)
    harness_pod: str = ""

    # -- plumbing -----------------------------------------------------------

    def kubectl(self, *argv: str, stdin: str | None = None, check: bool = True) -> str:
        done = subprocess.run(
            ["kubectl", *argv], input=stdin, capture_output=True, text=True, timeout=900
        )
        if check and done.returncode:
            raise RuntimeError(f"kubectl {' '.join(argv[:3])} failed: {done.stderr.strip()}")
        return done.stdout

    def kjson(self, *argv: str) -> Any:
        return json.loads(self.kubectl(*argv, "-o", "json"))

    def start_harness_pod(self) -> None:
        """Clone the app's Pod template into a standalone Pod for tool calls.

        Running the harness inside a serving replica doubles its memory (a
        second ``create_app()``) and OOM-kills it at its 512Mi limit. The clone
        keeps the app's image, env, and service account but carries no Service
        labels, probes, or Deployment ownership.
        """

        template = self.kjson("get", "deploy", "-n", self.args.app_namespace, self.args.app_deployment)
        spec = template["spec"]["template"]["spec"]
        container = next(c for c in spec["containers"] if c["name"] == "mcp")
        for key in ("livenessProbe", "readinessProbe", "startupProbe", "ports"):
            container.pop(key, None)
        container["command"] = ["/venv/bin/python", "-c", "import time; time.sleep(14400)"]
        container.pop("args", None)
        container["resources"] = {"requests": {"cpu": "250m", "memory": "512Mi"}, "limits": {"memory": "2Gi"}}
        spec["containers"] = [container]
        spec["restartPolicy"] = "Never"
        self.harness_pod = f"{self.name}-harness"
        pod = {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": self.harness_pod, "namespace": self.args.app_namespace,
                         "labels": {"purpose": "verify-recovery"}},
            "spec": spec,
        }
        self.kubectl("apply", "-f", "-", stdin=json.dumps(pod))
        self.kubectl("wait", "-n", self.args.app_namespace, "--for=condition=Ready",
                     f"pod/{self.harness_pod}", "--timeout=300s")

    def tool(self, name: str, args: dict[str, Any]) -> Any:
        out = self.kubectl(
            "exec", "-i", "-n", self.args.app_namespace, self.harness_pod,
            "-c", "mcp", "--", "/venv/bin/python", "-",
            self.args.subject, self.args.issuer, name, json.dumps(args),
            stdin=HARNESS,
        )
        marker = out.rfind("<<<RESULT>>>")
        if marker < 0:
            raise RuntimeError(f"{name} returned no result: {out[-500:]}")
        return json.loads(out[marker + len("<<<RESULT>>>"):])

    def wait(self, what: str, predicate, timeout: float, every: float = 5) -> float:
        start = time.monotonic()
        while time.monotonic() - start < timeout:
            if predicate():
                return time.monotonic() - start
            time.sleep(every)
        raise TimeoutError(f"timed out after {timeout:.0f}s waiting for {what}")

    def pod(self) -> dict[str, Any] | None:
        pods = self.kjson(
            "get", "pods", "-n", self.namespace, "-l", f"sandbox.platform/name={self.deployment}"
        )["items"]
        live = [p for p in pods if not p["metadata"].get("deletionTimestamp")]
        return live[0] if len(live) == 1 else None

    def ready_node(self) -> str | None:
        pod = self.pod()
        if not pod:
            return None
        ready = any(
            c["type"] == "Ready" and c["status"] == "True" for c in pod["status"].get("conditions", [])
        )
        return pod["spec"].get("nodeName") if ready else None

    def probe(self) -> dict[str, Any]:
        result = self.tool("run_python", {"sandbox": self.name, "code": PROBE, "timeout_seconds": 60})
        if result.get("status") != "completed" or result.get("exit_code"):
            raise RuntimeError(f"probe failed: {result}")
        return json.loads(result["output"].strip().splitlines()[-1])

    def checkpoint_request(self, suffix: str, *, stop: bool, resume: bool, reason: str) -> str:
        name = f"{self.name}-{suffix}"[:63]
        body = {
            "apiVersion": f"{GROUP}/{VERSION}",
            "kind": "SandboxCheckpoint",
            "metadata": {"name": name, "namespace": self.namespace},
            "spec": {
                "sandbox": self.deployment,
                "operation": "checkpoint",
                "stopAfterCheckpoint": stop,
                "resumeAfterCheckpoint": resume,
                "reason": reason,
            },
        }
        self.kubectl("apply", "-f", "-", stdin=json.dumps(body))
        self.wait(f"checkpoint request {name}", lambda: self.request_phase(name) in ("Completed", "Failed"), 900)
        if self.request_phase(name) != "Completed":
            raise RuntimeError(f"checkpoint request {name} failed")
        return name

    def request_phase(self, name: str) -> str:
        item = self.kjson("get", PLURAL, "-n", self.namespace, name)
        return item.get("status", {}).get("phase", "Pending")

    def sole_sandbox_node(self) -> dict[str, Any]:
        node = self.ready_node()
        if not node:
            raise RuntimeError("sandbox is not running")
        pods = self.kjson(
            "get", "pods", "-A", "--field-selector", f"spec.nodeName={node}",
            "-l", "sandbox.platform/kind=sandbox",
        )["items"]
        others = [p["metadata"]["name"] for p in pods if p["metadata"]["namespace"] != self.namespace
                  or p["metadata"]["labels"].get("sandbox.platform/name") != self.deployment]
        if others:
            raise RuntimeError(f"node {node} also hosts {others}; refusing to inject a fault there")
        return self.kjson("get", "node", node)

    def record(self, scenario: str, before_node: str, started: float, *, allow_rewind: bool) -> None:
        seconds = time.monotonic() - started
        after_node = self.ready_node() or "?"
        probe = self.probe()
        alive = probe["now"] - float(probe["last"][2]) < 5
        same_process = len(probe["pids"]) == 1
        problems = []
        if not alive:
            problems.append("ticker stopped")
        if not same_process:
            problems.append(f"process restarted {probe['pids']}")
        if probe["rewinds"] and not allow_rewind:
            problems.append("counter rewound")
        if scenario != "stop-start" and after_node == before_node:
            problems.append("did not move")
        detail = (
            f"{before_node} -> {after_node}, pid {probe['pids'][-1]}, "
            f"longest freeze {probe['max_gap']:.1f}s"
        )
        self.results.append(Result(scenario, not problems, seconds, "; ".join(problems) or detail))
        print(f"[{scenario}] {'PASS' if not problems else 'FAIL'} in {seconds:.0f}s: {detail}", flush=True)

    # -- lifecycle ----------------------------------------------------------

    def setup(self) -> None:
        self.start_harness_pod()
        print(f"creating sandbox {self.name}", flush=True)
        self.tool("--storage", {"storage": self.name, "size_gib": 2})
        self.tool("create_sandbox", {
            "sandbox": self.name, "image": "python", "memory_gib": 2,
            "storage": self.name, "storage_size_gib": 2, "startup_class": "durable",
        })
        deployments = self.kjson("get", "deploy", "-A", "-l", f"gvisor-sandbox/storage={self.name}")["items"]
        matches = [d for d in deployments if d["metadata"]["name"].endswith(f"-{self.name}")]
        if len(matches) != 1:
            raise RuntimeError(f"expected one Deployment for {self.name}, found {len(matches)}")
        self.namespace = matches[0]["metadata"]["namespace"]
        self.deployment = matches[0]["metadata"]["name"]
        self.wait("sandbox ready", lambda: self.ready_node() is not None, 600)
        self.tool("run_python", {
            "sandbox": self.name, "timeout_seconds": 30,
            "code": f"open('/workspace/ticker.py', 'w').write({TICKER!r})",
        })
        self.tool("run_command", {
            "sandbox": self.name, "timeout_seconds": 30,
            "argv": ["sh", "-c", "setsid nohup python /workspace/ticker.py >/dev/null 2>&1 </dev/null &"],
        })
        time.sleep(5)
        if self.probe()["lines"] < 3:
            raise RuntimeError("ticker did not start")

    def stop_start(self) -> None:
        node = self.ready_node()
        started = time.monotonic()
        self.tool("stop_sandbox", {"sandbox": self.name})
        self.wait("sandbox stopped", lambda: self.pod() is None and self.replicas() == 0, 900)
        self.tool("start_sandbox", {"sandbox": self.name})
        self.wait("sandbox ready", lambda: self.ready_node() is not None, 900)
        self.record("stop-start", node, started, allow_rewind=False)

    def replicas(self) -> int:
        return self.kjson("get", "deploy", "-n", self.namespace, self.deployment)["spec"].get("replicas", 0)

    def migrate(self) -> None:
        node = self.ready_node()
        # Cordon so the restore lands elsewhere; only blocks new scheduling.
        self.kubectl("cordon", node)
        self.cordoned.add(node)
        started = time.monotonic()
        try:
            self.checkpoint_request(
                f"migrate-{secrets.token_hex(2)}", stop=True, resume=True, reason="spot-karpenter-disrupted"
            )
            self.wait("sandbox ready", lambda: self.ready_node() is not None, 900)
        finally:
            self.kubectl("uncordon", node, check=False)
            self.cordoned.discard(node)
        self.record("migrate", node, started, allow_rewind=False)

    def spot(self) -> None:
        node = self.sole_sandbox_node()
        name = node["metadata"]["name"]
        if node["metadata"]["labels"].get("karpenter.sh/capacity-type") != "spot":
            # Move to a fresh node until Karpenter hands out Spot capacity.
            for _ in range(3):
                self.migrate_quietly()
                node = self.sole_sandbox_node()
                if node["metadata"]["labels"].get("karpenter.sh/capacity-type") == "spot":
                    break
            else:
                self.results.append(Result("spot", False, 0, "could not land on a Spot node"))
                return
            name = node["metadata"]["name"]
        instance = node["spec"]["providerID"].rsplit("/", 1)[-1]
        started = time.monotonic()
        with FisInterruption(self.args.region, instance) as fis:
            fis.start()
            self.wait(
                "sandbox ready elsewhere",
                lambda: (n := self.ready_node()) is not None and n != name,
                900,
            )
        self.record("spot", name, started, allow_rewind=False)

    def migrate_quietly(self) -> None:
        node = self.ready_node()
        self.kubectl("cordon", node)
        try:
            self.checkpoint_request(
                f"move-{secrets.token_hex(2)}", stop=True, resume=True, reason="spot-karpenter-disrupted"
            )
            self.wait("sandbox ready", lambda: self.ready_node() is not None, 900)
        finally:
            self.kubectl("uncordon", node, check=False)

    def terminate(self) -> None:
        # A fresh durable checkpoint is the recovery point.
        self.checkpoint_request(f"point-{secrets.token_hex(2)}", stop=False, resume=False, reason="manual")
        node = self.sole_sandbox_node()
        name = node["metadata"]["name"]
        instance = node["spec"]["providerID"].rsplit("/", 1)[-1]
        print(f"terminating {instance} ({name})", flush=True)
        started = time.monotonic()
        boto3.client("ec2", region_name=self.args.region).terminate_instances(InstanceIds=[instance])
        self.wait(
            "sandbox ready elsewhere",
            lambda: (n := self.ready_node()) is not None and n != name,
            1200,
            every=10,
        )
        self.record("terminate", name, started, allow_rewind=True)

    def cleanup(self) -> None:
        for node in list(self.cordoned):
            self.kubectl("uncordon", node, check=False)
        if self.args.keep or not self.deployment:
            self.delete_harness_pod()
            return
        print(f"deleting sandbox {self.name}", flush=True)
        self.tool("delete_sandbox", {"sandbox": self.name})
        self.tool("delete_persistent_storage", {"storage": self.name, "confirm_storage": self.name})
        self.kubectl("delete", PLURAL, "-n", self.namespace, "-l", f"sandbox.platform/name={self.deployment}",
                     "--ignore-not-found", check=False)
        for item in self.kjson("get", PLURAL, "-n", self.namespace)["items"]:
            if item["metadata"]["name"].startswith(f"{self.name}-"):
                self.kubectl("delete", PLURAL, "-n", self.namespace, item["metadata"]["name"], check=False)
        # Checkpoint snapshots and objects outlive the sandbox.
        ec2 = boto3.client("ec2", region_name=self.args.region)
        prefix = f"gVisor checkpoint {self.namespace}/{self.deployment}/"
        for page in ec2.get_paginator("describe_snapshots").paginate(
            OwnerIds=["self"], Filters=[{"Name": "description", "Values": [prefix + "*"]}]
        ):
            for snapshot in page["Snapshots"]:
                ec2.delete_snapshot(SnapshotId=snapshot["SnapshotId"])
        if self.args.checkpoint_bucket:
            bucket = boto3.resource("s3", region_name=self.args.region).Bucket(self.args.checkpoint_bucket)
            bucket.objects.filter(Prefix=f"checkpoints/{self.namespace}/{self.deployment}/").delete()
        self.delete_harness_pod()

    def delete_harness_pod(self) -> None:
        if self.harness_pod:
            self.kubectl("delete", "pod", "-n", self.args.app_namespace, self.harness_pod,
                         "--ignore-not-found", "--wait=false", check=False)


class FisInterruption:
    """A throwaway FIS role and template that interrupt one Spot instance."""

    def __init__(self, region: str, instance: str) -> None:
        self.iam = boto3.client("iam")
        self.fis = boto3.client("fis", region_name=region)
        account = boto3.client("sts").get_caller_identity()["Account"]
        self.arn = f"arn:aws:ec2:{region}:{account}:instance/{instance}"
        self.role = f"verify-recovery-fis-{secrets.token_hex(3)}"
        self.template = ""

    def __enter__(self) -> FisInterruption:
        trust = {"Version": "2012-10-17", "Statement": [{
            "Effect": "Allow", "Principal": {"Service": "fis.amazonaws.com"}, "Action": "sts:AssumeRole"}]}
        role = self.iam.create_role(RoleName=self.role, AssumeRolePolicyDocument=json.dumps(trust))["Role"]
        self.iam.put_role_policy(RoleName=self.role, PolicyName="send-interruption", PolicyDocument=json.dumps({
            "Version": "2012-10-17", "Statement": [
                {"Effect": "Allow", "Action": "ec2:SendSpotInstanceInterruptions", "Resource": self.arn},
                {"Effect": "Allow", "Action": "ec2:DescribeInstances", "Resource": "*"},
            ]}))
        time.sleep(15)  # IAM propagation
        self.template = self.fis.create_experiment_template(
            description="verify_recovery Spot interruption",
            roleArn=role["Arn"],
            stopConditions=[{"source": "none"}],
            targets={"inst": {"resourceType": "aws:ec2:spot-instance", "resourceArns": [self.arn],
                              "selectionMode": "ALL"}},
            actions={"interrupt": {"actionId": "aws:ec2:send-spot-instance-interruptions",
                                   "parameters": {"durationBeforeInterruption": "PT2M"},
                                   "targets": {"SpotInstances": "inst"}}},
            tags={"Purpose": "verify-recovery"},
        )["experimentTemplate"]["id"]
        return self

    def start(self) -> None:
        print(f"interrupting {self.arn.rsplit('/', 1)[-1]} via FIS", flush=True)
        self.fis.start_experiment(experimentTemplateId=self.template)

    def __exit__(self, *exc: object) -> None:
        if self.template:
            self.fis.delete_experiment_template(id=self.template)
        self.iam.delete_role_policy(RoleName=self.role, PolicyName="send-interruption")
        self.iam.delete_role(RoleName=self.role)


SCENARIOS = {"stop-start": Run.stop_start, "migrate": Run.migrate, "spot": Run.spot, "terminate": Run.terminate}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--subject", required=True, help="OAuth subject of the tenant to test as")
    parser.add_argument("--issuer", required=True, help="OAuth issuer of that subject")
    parser.add_argument("--scenarios", default="stop-start,migrate")
    parser.add_argument("--allow-ec2-faults", action="store_true", help="permit the spot and terminate scenarios")
    parser.add_argument("--name", default=f"verify-recovery-{secrets.token_hex(2)}")
    parser.add_argument("--app-namespace", default="default")
    parser.add_argument("--app-deployment", default="gvisor-chatgpt-app")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--checkpoint-bucket", help="also delete the sandbox's checkpoint objects here")
    parser.add_argument("--keep", action="store_true", help="leave the sandbox and its storage in place")
    args = parser.parse_args()

    scenarios = [item.strip() for item in args.scenarios.split(",") if item.strip()]
    unknown = set(scenarios) - set(SCENARIOS)
    if unknown:
        parser.error(f"unknown scenarios: {sorted(unknown)}")
    if {"spot", "terminate"} & set(scenarios) and not args.allow_ec2_faults:
        parser.error("spot and terminate inject real EC2 faults; pass --allow-ec2-faults")

    run = Run(args, args.name)
    try:
        run.setup()
        for scenario in scenarios:
            try:
                SCENARIOS[scenario](run)
            except Exception as exc:
                run.results.append(Result(scenario, False, 0, str(exc)))
                print(f"[{scenario}] FAIL: {exc}", flush=True)
                if run.ready_node() is None:
                    break
    finally:
        try:
            run.cleanup()
        finally:
            run.delete_harness_pod()

    print("\nscenario      result  seconds  detail")
    for item in run.results:
        print(f"{item.scenario:<13} {'PASS' if item.passed else 'FAIL':<7} {item.seconds:>7.0f}  {item.detail}")
    if not run.results or not all(item.passed for item in run.results):
        sys.exit(1)


if __name__ == "__main__":
    main()
