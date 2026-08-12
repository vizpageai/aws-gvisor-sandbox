from __future__ import annotations

import argparse
import subprocess
import sys
import textwrap
import time
from pathlib import Path

APP_LABEL = "muse-glimmer-llama"
MODEL_REPO = "meta-models/Muse-Glimmer-30B-GGUF"
MODEL_FILE = "muse-glimmer-30B-kquant-17gb.gguf"
MODEL_NAME = "muse-glimmer-30B"


def run(command: list[str], *, check: bool = True, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(command, input=input_text, capture_output=True, text=True, check=False)
    if check and completed.returncode != 0:
        details = completed.stderr.strip() or completed.stdout.strip() or f"exit code {completed.returncode}"
        raise RuntimeError(f"Command failed: {' '.join(command)}\n{details}")
    return completed


def kubectl_apply(yaml_text: str) -> None:
    run(["kubectl", "apply", "-f", "-"], input_text=yaml_text)


def scale_nodegroup(region: str, cluster: str, nodegroup: str, desired: int) -> None:
    run(
        [
            "aws",
            "eks",
            "update-nodegroup-config",
            "--region",
            region,
            "--cluster-name",
            cluster,
            "--nodegroup-name",
            nodegroup,
            "--scaling-config",
            f"minSize=0,maxSize=1,desiredSize={desired}",
        ]
    )


def wait_for_rollout(namespace: str, timeout_seconds: int) -> None:
    run(
        [
            "kubectl",
            "rollout",
            "status",
            f"deployment/{APP_LABEL}",
            "-n",
            namespace,
            f"--timeout={timeout_seconds}s",
        ]
    )


def wait_for_health(namespace: str, local_port: int, timeout_seconds: int) -> subprocess.Popen[str]:
    port_forward = subprocess.Popen(
        [
            "kubectl",
            "port-forward",
            "-n",
            namespace,
            f"svc/{APP_LABEL}",
            f"{local_port}:8080",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    health_url = f"http://127.0.0.1:{local_port}/health"
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if run(["curl", "-fsS", health_url], check=False).returncode == 0:
            return port_forward
        if port_forward.poll() is not None:
            output = port_forward.stdout.read() if port_forward.stdout else ""
            raise RuntimeError(f"kubectl port-forward exited early:\n{output}")
        time.sleep(3)
    port_forward.terminate()
    raise TimeoutError(f"Timed out waiting for {health_url}")


def resources_yaml(args: argparse.Namespace) -> str:
    node_selector_key, node_selector_value = args.selector.split("=", 1)
    model_url = f"https://huggingface.co/{MODEL_REPO}/resolve/main/{MODEL_FILE}"
    return textwrap.dedent(
        f"""
        apiVersion: v1
        kind: PersistentVolumeClaim
        metadata:
          name: {APP_LABEL}-cache
          namespace: {args.namespace}
          labels:
            app: {APP_LABEL}
        spec:
          accessModes:
          - ReadWriteOnce
          storageClassName: {args.storage_class}
          resources:
            requests:
              storage: {args.cache_size}
        ---
        apiVersion: apps/v1
        kind: Deployment
        metadata:
          name: {APP_LABEL}
          namespace: {args.namespace}
          labels:
            app: {APP_LABEL}
        spec:
          replicas: 1
          progressDeadlineSeconds: {args.timeout}
          strategy:
            type: Recreate
          selector:
            matchLabels:
              app: {APP_LABEL}
          template:
            metadata:
              labels:
                app: {APP_LABEL}
            spec:
              runtimeClassName: gvisor-nvproxy
              nodeSelector:
                {node_selector_key}: "{node_selector_value}"
              containers:
              - name: llama-server
                image: {args.image}
                imagePullPolicy: IfNotPresent
                ports:
                - name: http
                  containerPort: 8080
                command:
                - sh
                - -lc
                args:
                - |
                  set -eu
                  model=/models/{MODEL_FILE}
                  partial="$model.partial"
                  if [ ! -s "$model" ]; then
                    rm -f "$partial"
                    curl --fail --location --retry 5 --retry-all-errors --output "$partial" {model_url}
                    test "$(stat -c %s "$partial")" -gt 16000000000
                    mv "$partial" "$model"
                  fi
                  exec /app/llama-server \\
                    --model "$model" \\
                    --alias {MODEL_NAME} \\
                    --host 0.0.0.0 --port 8080 \\
                    --n-gpu-layers 99 \\
                    --ctx-size {args.context_size} \\
                    --parallel 1 \\
                    --jinja \\
                    --temp 1.0 --top-p 0.95 --top-k 64
                resources:
                  requests:
                    cpu: "{args.cpu}"
                    memory: {args.memory}
                    nvidia.com/gpu: "1"
                  limits:
                    cpu: "{args.cpu_limit}"
                    memory: {args.memory_limit}
                    nvidia.com/gpu: "1"
                volumeMounts:
                - name: model-cache
                  mountPath: /models
                startupProbe:
                  httpGet:
                    path: /health
                    port: 8080
                  periodSeconds: 10
                  timeoutSeconds: 3
                  failureThreshold: 360
                readinessProbe:
                  httpGet:
                    path: /health
                    port: 8080
                  periodSeconds: 10
                  timeoutSeconds: 3
                livenessProbe:
                  httpGet:
                    path: /health
                    port: 8080
                  periodSeconds: 30
                  timeoutSeconds: 3
                  failureThreshold: 5
              volumes:
              - name: model-cache
                persistentVolumeClaim:
                  claimName: {APP_LABEL}-cache
        ---
        apiVersion: v1
        kind: Service
        metadata:
          name: {APP_LABEL}
          namespace: {args.namespace}
          labels:
            app: {APP_LABEL}
        spec:
          type: ClusterIP
          selector:
            app: {APP_LABEL}
          ports:
          - name: http
            port: 8080
            targetPort: 8080
        """
    ).strip() + "\n"


def write_client_example(path: Path, base_url: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f'''from openai import OpenAI

client = OpenAI(base_url="{base_url}", api_key="EMPTY")
response = client.chat.completions.create(
    model="{MODEL_NAME}",
    messages=[{{"role": "user", "content": "Explain gVisor GPU isolation in two sentences."}}],
    temperature=1.0,
    max_tokens=512,
    extra_body={{"chat_template_kwargs": {{"reasoning_strength": "low"}}}},
)
print(response.choices[0].message.content)
''',
        encoding="utf-8",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Deploy Muse Glimmer with llama-server behind an inference endpoint.")
    parser.add_argument("--namespace", default="default")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--cluster", default="gvisor-eks")
    parser.add_argument("--nodegroup", default="gvisor-eks-gpu-test")
    parser.add_argument("--selector", default="accelerator=nvidia")
    parser.add_argument("--storage-class", default="gp3")
    parser.add_argument("--cache-size", default="30Gi")
    parser.add_argument("--image", default="ghcr.io/ggml-org/llama.cpp:light-cuda12-b10362")
    parser.add_argument("--context-size", type=int, default=8192)
    parser.add_argument("--cpu", default="2")
    parser.add_argument("--cpu-limit", default="4")
    parser.add_argument("--memory", default="10Gi")
    parser.add_argument("--memory-limit", default="12Gi")
    parser.add_argument("--timeout", type=int, default=3600)
    parser.add_argument("--local-port", type=int, default=8080)
    parser.add_argument("--scale-up", action="store_true")
    parser.add_argument("--scale-down", action="store_true")
    parser.add_argument("--port-forward", action="store_true", help="Keep a local endpoint open until Ctrl+C.")
    parser.add_argument("--write-client", default="artifacts/muse-glimmer/openai_client_example.py")
    parser.add_argument("--delete", action="store_true", help="Delete the server and service; keep cached weights.")
    parser.add_argument("--delete-cache", action="store_true", help="Also delete the model-cache PVC with --delete.")
    args = parser.parse_args()

    if args.delete:
        resources = "deployment,service,pvc" if args.delete_cache else "deployment,service"
        run(["kubectl", "delete", resources, "-n", args.namespace, "-l", f"app={APP_LABEL}"], check=False)
        if args.scale_down:
            scale_nodegroup(args.region, args.cluster, args.nodegroup, desired=0)
        return

    if args.delete_cache:
        parser.error("--delete-cache requires --delete")
    if args.scale_up:
        scale_nodegroup(args.region, args.cluster, args.nodegroup, desired=1)

    print("Applying Muse Glimmer PVC, Deployment, and Service...")
    kubectl_apply(resources_yaml(args))
    print("Waiting for llama-server. The first startup downloads 16.8 GB; later starts reuse EBS...")
    wait_for_rollout(args.namespace, args.timeout)

    cluster_base_url = f"http://{APP_LABEL}.{args.namespace}.svc.cluster.local:8080/v1"
    local_base_url = f"http://127.0.0.1:{args.local_port}/v1"
    write_client_example(Path(args.write_client), local_base_url)
    print(f"Cluster-internal base_url: {cluster_base_url}")
    print(f"Local base_url after port-forward: {local_base_url}")
    print(f"Client example: {Path(args.write_client).resolve()}")
    print(f"Port-forward: kubectl port-forward -n {args.namespace} svc/{APP_LABEL} {args.local_port}:8080")

    if args.port_forward:
        proc = wait_for_health(args.namespace, args.local_port, args.timeout)
        print(f"API ready: {local_base_url}")
        try:
            proc.wait()
        except KeyboardInterrupt:
            proc.terminate()

    if args.scale_down:
        print("The server remains deployed, so the GPU node was not scaled down. Delete it before scaling down.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from exc
