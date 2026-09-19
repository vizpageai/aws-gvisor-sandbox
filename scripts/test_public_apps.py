"""Live MCP-controller integration test for preview and production web applications.

Run this script inside a deployed gvisor-chatgpt-app Pod so it uses the same
Kubernetes identity, AWS configuration, feature flags, and network paths as the
service. It selects an active paid test-capable tenant but never prints tenant
identity data. All resource names are fixed and cleanup is safe and repeatable.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import os
import time
from typing import Any

import boto3
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken

from gvisor_chatgpt_app import server

FASTAPI_SANDBOX = "it-fastapi-0914"
NEXT_SANDBOX = "it-nextjs-0914"
FASTAPI_STORAGE = "it-fastapi-vol-0914"
NEXT_STORAGE = "it-nextjs-vol-0914"
APPS = {
    "fastapi_preview": "it-fa-prev-0914",
    "fastapi_production": "it-fa-prod-0914",
    "next_preview": "it-next-prev-0914",
    "next_production": "it-next-prod-0914",
}


def select_tenant() -> dict[str, Any]:
    supplied = os.getenv("PUBLIC_APP_TEST_TENANT_B64")
    if supplied:
        return json.loads(base64.b64decode(supplied).decode())
    table = boto3.resource("dynamodb", region_name=os.getenv("AWS_REGION", "us-east-1")).Table(
        os.environ["GVISOR_APP_USER_TABLE"]
    )
    records = table.scan().get("Items", [])
    order = {"advanced": 4, "builder": 3, "personal": 2}
    candidates = [
        record
        for record in records
        if record.get("status") == "active"
        and record.get("billing_subscription_status") in {"active", "trialing"}
        and record.get("billing_plan") in order
        and int(record.get("billing_included_microusd", 0)) + int(record.get("billing_purchased_microusd", 0)) > 100_000
    ]
    if not candidates:
        raise RuntimeError("no active paid tenant with sufficient test credit is available")
    return max(candidates, key=lambda record: order[str(record["billing_plan"])])


async def main(cleanup_only: bool, production_only: bool = False) -> None:
    record = select_tenant()
    server._tenant_record = lambda: dict(record)  # type: ignore[method-assign]
    app = server.create_app()
    token = AccessToken(
        token="internal-integration-test",
        client_id="internal-integration-test",
        scopes=[server._read_scope(), server._write_scope()],
        subject="internal-integration-test",
        claims={"iss": "internal-integration-test"},
    )
    context = auth_context_var.set(AuthenticatedUser(token))

    async def call(name: str, **arguments: Any) -> Any:
        print(f"CALL {name}", flush=True)
        return await app._tool_manager._tools[name].fn(**arguments)

    async def ignore(name: str, **arguments: Any) -> None:
        try:
            await call(name, **arguments)
        except Exception as exc:
            print(f"IGNORE {name}: {type(exc).__name__}", flush=True)

    async def cleanup() -> None:
        await ignore("disable_sandbox_app", app_name=APPS["fastapi_preview"])
        await ignore("disable_sandbox_app", app_name=APPS["next_preview"])
        await ignore("delete_deployed_app", app_name=APPS["fastapi_production"])
        await ignore("delete_deployed_app", app_name=APPS["next_production"])
        await ignore("delete_sandbox", sandbox=FASTAPI_SANDBOX)
        await ignore("delete_sandbox", sandbox=NEXT_SANDBOX)
        await ignore("delete_persistent_storage", storage=FASTAPI_STORAGE, confirm_storage=FASTAPI_STORAGE)
        await ignore("delete_persistent_storage", storage=NEXT_STORAGE, confirm_storage=NEXT_STORAGE)

    async def wait_ready(name: str, timeout: int = 600) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = await call("get_sandbox", sandbox=name)
            if status.get("ready"):
                return
            await asyncio.sleep(2)
        raise TimeoutError(f"sandbox {name} did not become ready")

    try:
        if production_only:
            await ignore("disable_sandbox_app", app_name=APPS["fastapi_preview"])
            await ignore("disable_sandbox_app", app_name=APPS["next_preview"])
            results: dict[str, Any] = {}
            with contextlib.suppress(Exception):
                results["fastapi_production"] = await call(
                    "list_public_apps"
                )
            await ignore("delete_deployed_app", app_name=APPS["next_production"])
            results["next_production"] = await call(
                "deploy_sandbox_app",
                source_sandbox=NEXT_SANDBOX,
                app_name=APPS["next_production"],
                start_command=["sh", "-c", "HOSTNAME=0.0.0.0 exec node server.js"],
                port=3001,
                source_path="/workspace/release",
                build_path="/workspace",
                build_command=[
                    "sh",
                    "-c",
                    "NEXT_DIST_DIR=.next-prod npm run build && rm -rf release && mkdir -p release/.next-prod && cp -R .next-prod/standalone/. release/ && cp -R .next-prod/static release/.next-prod/static",
                ],
                health_path="/api/health",
            )
            results["fastapi_scaled"] = await call(
                "scale_deployed_app", app_name=APPS["fastapi_production"], replicas=2
            )
            results["next_scaled"] = await call(
                "scale_deployed_app", app_name=APPS["next_production"], replicas=2
            )
            print("RESULT " + json.dumps(results, default=str), flush=True)
            return
        await cleanup()
        if cleanup_only:
            print(json.dumps({"cleaned": True}), flush=True)
            return

        await call("create_persistent_storage", storage=FASTAPI_STORAGE, size_gib=8)
        await call("create_persistent_storage", storage=NEXT_STORAGE, size_gib=8)
        await call(
            "create_sandbox",
            sandbox=FASTAPI_SANDBOX,
            image="python",
            security_profile="developer",
            storage=FASTAPI_STORAGE,
        )
        await call(
            "create_sandbox",
            sandbox=NEXT_SANDBOX,
            image="node",
            security_profile="developer",
            storage=NEXT_STORAGE,
        )
        await asyncio.gather(wait_ready(FASTAPI_SANDBOX), wait_ready(NEXT_SANDBOX))

        fastapi_source = '''from fastapi import FastAPI
from fastapi.responses import HTMLResponse

app = FastAPI()

@app.get("/health")
def health():
    return {"status": "ok", "framework": "fastapi"}

@app.get("/api/message")
def message():
    return {"message": "FastAPI production replica is healthy"}

@app.get("/", response_class=HTMLResponse)
def index():
    return """<!doctype html><html><body><h1>Static + FastAPI</h1><p id='message'>Loading...</p><script>fetch('/api/message').then(r=>r.json()).then(v=>message.textContent=v.message)</script></body></html>"""
'''
        await call("write_workspace_file", sandbox=FASTAPI_SANDBOX, path="app.py", content=fastapi_source)
        installed = await call(
            "run_command",
            sandbox=FASTAPI_SANDBOX,
            argv=[
                "python",
                "-m",
                "pip",
                "install",
                "--no-cache-dir",
                "--target",
                "/workspace/vendor",
                "fastapi",
                "uvicorn",
            ],
            timeout_seconds=600,
        )
        if installed.get("exit_code") != 0:
            raise RuntimeError(f"FastAPI dependency installation failed: {installed}")
        fastapi_start = [
            "sh",
            "-c",
            "PYTHONPATH=/workspace/vendor exec python -m uvicorn app:app --host 0.0.0.0 --port 8000",
        ]
        started = await call(
            "run_command",
            sandbox=FASTAPI_SANDBOX,
            argv=[
                "sh",
                "-c",
                "nohup sh -c 'PYTHONPATH=/workspace/vendor exec python -m uvicorn app:app --host 0.0.0.0 --port 8000' >/workspace/fastapi.log 2>&1 & echo $!",
            ],
        )
        if started.get("exit_code") != 0:
            raise RuntimeError(f"FastAPI preview failed to start: {started}")

        package = """{"name":"vizpage-next-integration","private":true,"scripts":{"dev":"next dev","build":"next build","start":"next start"},"dependencies":{"next":"15.5.2","react":"19.1.1","react-dom":"19.1.1"}}"""
        config = """const nextConfig = { output: "standalone", distDir: process.env.NEXT_DIST_DIR || ".next" }; export default nextConfig;"""
        layout = """export default function RootLayout({children}){return <html><body>{children}</body></html>}"""
        page = """export default function Home(){return <main><h1>Next.js full stack</h1><p id="server">Rendered by a production sandbox.</p></main>}"""
        health = """export async function GET(){return Response.json({status:"ok",framework:"nextjs"})}"""
        message = """export async function GET(){return Response.json({message:"Next.js full-stack API is healthy"})}"""
        await call("write_workspace_file", sandbox=NEXT_SANDBOX, path="package.json", content=package)
        await call("write_workspace_file", sandbox=NEXT_SANDBOX, path="next.config.mjs", content=config)
        await call("write_workspace_file", sandbox=NEXT_SANDBOX, path="app/layout.js", content=layout)
        await call("write_workspace_file", sandbox=NEXT_SANDBOX, path="app/page.js", content=page)
        await call("write_workspace_file", sandbox=NEXT_SANDBOX, path="app/api/health/route.js", content=health)
        await call("write_workspace_file", sandbox=NEXT_SANDBOX, path="app/api/message/route.js", content=message)
        installed = await call(
            "run_command",
            sandbox=NEXT_SANDBOX,
            argv=["npm", "install", "--no-audit", "--no-fund"],
            timeout_seconds=900,
        )
        if installed.get("exit_code") != 0:
            raise RuntimeError(f"Next.js dependency installation failed: {installed}")
        started = await call(
            "run_command",
            sandbox=NEXT_SANDBOX,
            argv=[
                "sh",
                "-c",
                "nohup npm run dev -- --hostname 0.0.0.0 --port 3001 >/workspace/next.log 2>&1 & echo $!",
            ],
        )
        if started.get("exit_code") != 0:
            raise RuntimeError(f"Next.js preview failed to start: {started}")
        await asyncio.sleep(8)

        results: dict[str, Any] = {}
        results["fastapi_preview"] = await call(
            "expose_sandbox_app",
            sandbox=FASTAPI_SANDBOX,
            port=8000,
            app_name=APPS["fastapi_preview"],
            health_path="/health",
            expires_seconds=3600,
        )
        results["next_preview"] = await call(
            "expose_sandbox_app",
            sandbox=NEXT_SANDBOX,
            port=3001,
            app_name=APPS["next_preview"],
            health_path="/api/health",
            expires_seconds=3600,
        )
        results["fastapi_production"] = await call(
            "deploy_sandbox_app",
            source_sandbox=FASTAPI_SANDBOX,
            app_name=APPS["fastapi_production"],
            start_command=fastapi_start,
            port=8000,
            source_path="/workspace",
            health_path="/health",
        )
        results["next_production"] = await call(
            "deploy_sandbox_app",
            source_sandbox=NEXT_SANDBOX,
            app_name=APPS["next_production"],
            start_command=["sh", "-c", "HOSTNAME=0.0.0.0 exec node server.js"],
            port=3001,
            source_path="/workspace/release",
            build_path="/workspace",
            build_command=[
                "sh",
                "-c",
                "NEXT_DIST_DIR=.next-prod npm run build && rm -rf release && mkdir -p release/.next-prod && cp -R .next-prod/standalone/. release/ && cp -R .next-prod/static release/.next-prod/static",
            ],
            health_path="/api/health",
        )
        results["fastapi_scaled"] = await call("scale_deployed_app", app_name=APPS["fastapi_production"], replicas=2)
        results["next_scaled"] = await call("scale_deployed_app", app_name=APPS["next_production"], replicas=2)
        print("RESULT " + json.dumps(results, default=str), flush=True)
    finally:
        auth_context_var.reset(context)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--cleanup", action="store_true")
    parser.add_argument("--production-only", action="store_true")
    parser.add_argument("--select-tenant", action="store_true")
    arguments = parser.parse_args()
    if arguments.select_tenant:
        encoded = base64.b64encode(json.dumps(select_tenant(), default=str).encode()).decode()
        print(encoded)
    else:
        asyncio.run(main(arguments.cleanup, arguments.production_only))
