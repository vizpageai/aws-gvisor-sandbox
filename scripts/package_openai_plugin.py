"""Validate and zip the ChatGPT directory plugin package in plugin/atl-sandbox.

usage: python scripts/package_openai_plugin.py

Checks the limits OpenAI enforces at submission (docs:
https://developers.openai.com/plugins/deploy/submission), confirms every tool a
review case names is in the public (publication-mode) tool set, and writes
dist/atl-sandbox-plugin-<version>.zip with plugin.json at the ZIP root.
"""

from __future__ import annotations

import asyncio
import json
import os
import struct
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugin" / "atl-sandbox"
LIMITS = {"displayName": 30, "shortDescription": 30, "longDescription": 4000, "developerName": 80}
URL_FIELDS = ("websiteURL", "supportURL", "privacyPolicyURL", "termsOfServiceURL")
FORBIDDEN_REVIEW_KEYS = ("test_credentials", "reviewer_instructions")


def png_size(path: Path) -> tuple[int, int]:
    header = path.read_bytes()[:24]
    if header[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError(f"{path.name} is not a PNG")
    return struct.unpack(">II", header[16:24])


def public_tool_names() -> set[str]:
    os.environ.update(
        {
            "GVISOR_APP_RESOURCE_URL": "https://atl.example/mcp",
            "GVISOR_APP_DEV_TOKEN": "packaging-check",
            "GVISOR_APP_MCP_PUBLICATION_MODE": "true",
            "GVISOR_APP_GPU_ENABLED": "true",
            "GVISOR_APP_PUBLIC_APPS_ENABLED": "true",
            "GVISOR_APP_PUBLIC_APP_PREVIEWS_ENABLED": "true",
            "GVISOR_APP_PUBLIC_APP_DEPLOYMENTS_ENABLED": "true",
            "GVISOR_APP_PUBLIC_APP_SCALING_ENABLED": "true",
        }
    )
    os.environ.pop("KUBERNETES_SERVICE_HOST", None)
    sys.path.insert(0, str(ROOT / "src"))
    from gvisor_chatgpt_app import server

    return {tool.name for tool in asyncio.run(server.create_app().list_tools())}


def main() -> int:
    errors: list[str] = []
    manifest = json.loads((PLUGIN / "plugin.json").read_text(encoding="utf-8"))
    mcp = json.loads((PLUGIN / "mcp.json").read_text(encoding="utf-8"))
    openai = manifest["extensions"]["com.openai"]
    interface = openai["interface"]

    if len(manifest["name"]) > 64 or not manifest["name"].replace("-", "").isalnum():
        errors.append("name must be kebab-case and at most 64 characters")
    for field, limit in LIMITS.items():
        if not interface.get(field):
            errors.append(f"interface.{field} is required")
        elif len(interface[field]) > limit:
            errors.append(f"interface.{field} is {len(interface[field])} characters; limit {limit}")
    for field in URL_FIELDS:
        if not str(interface.get(field, "")).startswith("https://"):
            errors.append(f"interface.{field} must be an HTTPS URL")
    capabilities = interface.get("capabilities", [])
    if len(capabilities) > 20 or any(len(item) > 120 for item in capabilities):
        errors.append("capabilities: at most 20 labels of at most 120 characters")
    prompts = interface.get("defaultPrompt", [])
    if len(prompts) > 3 or any(len(item) > 128 or "@" in item for item in prompts):
        errors.append("defaultPrompt: at most 3 prompts, 128 characters each, no @mentions")
    for key in ("logo", "composerIcon"):
        path = PLUGIN / interface[key].removeprefix("./")
        width, height = png_size(path)
        if width != height or width < 48 or width > 4096 or path.stat().st_size > 5 * 1024 * 1024:
            errors.append(f"{key} must be square, 48-4096 px, at most 5 MiB (got {width}x{height})")

    servers = mcp.get("mcpServers", {})
    if len(servers) != 1:
        errors.append("plugin-level review cases require exactly one MCP server")
    for name, server_config in servers.items():
        if server_config.get("type") != "streamable-http" or not server_config.get("url", "").startswith("https://"):
            errors.append(f"mcp server {name} must be streamable-http over HTTPS")

    review = openai.get("review", {})
    for key in FORBIDDEN_REVIEW_KEYS:
        if key in review:
            errors.append(f"review.{key} must not be in the package; enter it in the dashboard")
    cases = review.get("test_cases", {})
    positive, negative = cases.get("positive", []), cases.get("negative", [])
    if len(positive) != 5 or len(negative) != 3:
        errors.append(f"need exactly 5 positive and 3 negative cases (got {len(positive)} and {len(negative)})")
    tools = public_tool_names()
    for case in positive:
        for key in ("description", "prompt", "tools_triggered", "expected_behavior"):
            if not case.get(key):
                errors.append(f"positive case missing {key}: {case.get('description', '?')[:40]}")
        for tool in (part.strip() for part in case.get("tools_triggered", "").split(",")):
            if tool and tool not in tools:
                errors.append(f"test case names {tool}, which is not a public tool")
    for case in negative:
        if not case.get("description") or not case.get("prompt"):
            errors.append("negative cases need a description and a prompt")

    if errors:
        print("Package is not ready:")
        for error in errors:
            print(f"  - {error}")
        return 1

    dist = ROOT / "dist"
    dist.mkdir(exist_ok=True)
    target = dist / f"{manifest['name']}-plugin-{manifest['version']}.zip"
    files = sorted(path for path in PLUGIN.rglob("*") if path.is_file())
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in files:
            archive.write(path, path.relative_to(PLUGIN).as_posix())
    print(f"OK: {len(tools)} public tools; {len(positive)} positive and {len(negative)} negative cases")
    print(f"wrote {target.relative_to(ROOT)}:")
    for path in files:
        print(f"  {path.relative_to(PLUGIN).as_posix()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
