from __future__ import annotations

import io
import os
import tarfile
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

from gvisor_chatgpt_app import server
from gvisor_chatgpt_app.app_exposure import (
    PublicApp,
    PublicAppResources,
    PublicAppStore,
    deployments_enabled,
    feature_enabled,
    previews_enabled,
    safe_health_path,
    safe_public_port,
    safe_source_path,
    scaling_enabled,
    validate_release_archive,
)
from gvisor_sandbox.platform import PROCESS_SUPERVISOR_SCRIPT


def _archive(name: str, content: bytes = b"hello") -> bytes:
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        info = tarfile.TarInfo(name)
        info.size = len(content)
        archive.addfile(info, io.BytesIO(content))
    return output.getvalue()


def test_public_app_alb_has_a_permanent_zero_compute_anchor() -> None:
    manifest = Path(__file__).parents[1] / "examples" / "chatgpt_app_k8s.yaml"
    documents = [item for item in yaml.safe_load_all(manifest.read_text(encoding="utf-8")) if item]
    anchor = next(
        item
        for item in documents
        if item.get("kind") == "Ingress" and item.get("metadata", {}).get("name") == "gvisor-public-alb-anchor"
    )

    annotations = anchor["metadata"]["annotations"]
    assert annotations["alb.ingress.kubernetes.io/group.name"] == "gvisor-public"
    assert annotations["alb.ingress.kubernetes.io/scheme"] == "internet-facing"
    backend = anchor["spec"]["rules"][0]["http"]["paths"][0]
    assert anchor["spec"]["rules"][0]["host"] == "anchor.apps.vizpageai.com"
    assert backend["path"] == "/health"
    assert backend["backend"]["service"] == {"name": "gvisor-chatgpt-edge", "port": {"number": 8080}}


def _app() -> PublicApp:
    return PublicApp(
        tenant_id="a" * 24,
        name="demo",
        kind="preview",
        sandbox="dev",
        internal_sandbox=f"cgpt-{'a' * 24}-dev",
        namespace=f"tenant-{'a' * 24}",
        public_id="1" * 16,
        port=3000,
        health_path="/health",
        hostname=f"demo-{'1' * 16}.apps.example.com",
    )


def test_public_app_flags_are_independently_disableable() -> None:
    with patch.dict(os.environ, {}, clear=True):
        assert not feature_enabled()
        assert not previews_enabled()
        assert not deployments_enabled()
        assert not scaling_enabled()
    with patch.dict(
        os.environ,
        {
            "GVISOR_APP_PUBLIC_APPS_ENABLED": "true",
            "GVISOR_APP_PUBLIC_APP_PREVIEWS_ENABLED": "true",
        },
        clear=True,
    ):
        assert feature_enabled()
        assert previews_enabled()
        assert not deployments_enabled()
        assert not scaling_enabled()


def test_public_app_input_validation_blocks_internal_ports_and_traversal() -> None:
    assert safe_public_port(3000) == 3000
    assert safe_health_path("/health") == "/health"
    assert safe_source_path("/workspace/api") == "/workspace/api"
    with pytest.raises(ValueError):
        safe_public_port(5432)
    with pytest.raises(ValueError):
        safe_source_path("/etc")
    with pytest.raises(ValueError):
        safe_health_path("health")


def test_release_validation_rejects_credentials_and_accepts_application_files() -> None:
    validate_release_archive(_archive("./app.py"), maximum_bytes=10_000, maximum_files=10)
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        archive.addfile(tarfile.TarInfo("."))
        archive.addfile(tarfile.TarInfo("./app.py"), io.BytesIO())
    validate_release_archive(output.getvalue(), maximum_bytes=10_000, maximum_files=10)
    with pytest.raises(ValueError, match="credential"):
        validate_release_archive(_archive("./.env"), maximum_bytes=10_000, maximum_files=10)


def test_release_validation_allows_internal_symlinks_and_rejects_escape() -> None:
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        package = tarfile.TarInfo("node_modules/tool/index.js")
        package.size = 0
        archive.addfile(package, io.BytesIO())
        link = tarfile.TarInfo("node_modules/.bin/tool")
        link.type = tarfile.SYMTYPE
        link.linkname = "../tool/index.js"
        archive.addfile(link)
    validate_release_archive(output.getvalue(), maximum_bytes=10_000, maximum_files=10)

    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        link = tarfile.TarInfo("bin/tool")
        link.type = tarfile.SYMTYPE
        link.linkname = "../../etc/passwd"
        archive.addfile(link)
    with pytest.raises(ValueError, match="unsafe symbolic link"):
        validate_release_archive(output.getvalue(), maximum_bytes=10_000, maximum_files=10)


def test_public_app_resources_target_only_owned_sandbox_and_selected_port() -> None:
    core = MagicMock()
    networking = MagicMock()
    resources = PublicAppResources(core, networking)
    with patch.dict(
        os.environ,
        {
            "GVISOR_APP_PUBLIC_APP_INGRESS_CIDRS": "10.0.1.0/24,10.0.2.0/24",
            "GVISOR_APP_PUBLIC_APP_ALB_GROUP": "shared-apps",
        },
        clear=True,
    ):
        resources.apply(_app())

    service = core.create_namespaced_service.call_args.args[1]
    assert service.spec.type == "ClusterIP"
    assert service.spec.selector["sandbox.platform/name"].endswith("-dev")
    assert service.spec.ports[0].target_port == 3000
    policy = networking.create_namespaced_network_policy.call_args.args[1]
    assert policy.spec.ingress[0].ports[0].port == 3000
    ingress = networking.create_namespaced_ingress.call_args.args[1]
    assert ingress.spec.rules[0].host == _app().hostname
    assert ingress.metadata.annotations["alb.ingress.kubernetes.io/group.name"] == "shared-apps"


def test_public_app_resource_delete_attempts_all_resources_after_one_failure() -> None:
    core = MagicMock()
    networking = MagicMock()
    failure = RuntimeError("ingress API unavailable")
    networking.delete_namespaced_ingress.side_effect = failure
    resources = PublicAppResources(core, networking)

    with pytest.raises(RuntimeError, match="ingress API unavailable"):
        resources.delete(_app())

    networking.delete_namespaced_network_policy.assert_called_once()
    core.delete_namespaced_service.assert_called_once()


def test_replica_update_uses_optimistic_concurrency() -> None:
    table = MagicMock()
    store = PublicAppStore(table)
    with patch.object(store, "get", return_value=_app()):
        store.update_replicas("a" * 24, "demo", 3, expected_replicas=1)
    request = table.update_item.call_args.kwargs
    assert "#replicas=:expected" in request["ConditionExpression"]
    assert request["ExpressionAttributeValues"][":expected"] == 1
    assert request["ExpressionAttributeValues"][":replicas"] == 3


def test_deployment_reservation_is_tenant_scoped_and_expirable() -> None:
    table = MagicMock()
    store = PublicAppStore(table)

    assert store.reserve_deployment("a" * 24, "demo", "owner-1", lease_seconds=900)

    request = table.put_item.call_args.kwargs
    assert request["Item"]["tenant_id"] == "a" * 24
    assert request["Item"]["resource_key"] == "APP_DEPLOYMENT#demo"
    assert request["Item"]["owner_token"] == "owner-1"
    assert request["Item"]["lease_expires"] == request["Item"]["expires_at"]
    assert "lease_expires < :now" in request["ConditionExpression"]


def test_deployment_reservation_release_is_owner_conditional() -> None:
    table = MagicMock()
    store = PublicAppStore(table)

    store.release_deployment("a" * 24, "demo", "owner-1")

    request = table.delete_item.call_args.kwargs
    assert request["Key"]["resource_key"] == "APP_DEPLOYMENT#demo"
    assert request["ConditionExpression"] == "owner_token = :owner"
    assert request["ExpressionAttributeValues"] == {":owner": "owner-1"}


def test_concurrent_deployment_reservation_does_not_launch_a_second_owner() -> None:
    from botocore.exceptions import ClientError

    table = MagicMock()
    table.put_item.side_effect = ClientError(
        {"Error": {"Code": "ConditionalCheckFailedException", "Message": "reserved"}},
        "PutItem",
    )
    store = PublicAppStore(table)

    assert not store.reserve_deployment("a" * 24, "demo", "owner-2")


def test_concurrent_deployment_wait_returns_the_winning_app() -> None:
    table = MagicMock()
    table.get_item.return_value = {"Item": {"lease_expires": int(time.time()) + 60}}
    store = PublicAppStore(table)
    expected = _app()

    with (
        patch.object(store, "get", side_effect=[KeyError("pending"), expected]),
        patch("gvisor_chatgpt_app.app_exposure.time.sleep"),
    ):
        actual = store.wait_for_deployment("a" * 24, "demo", timeout_seconds=5)

    assert actual is expected


def test_public_app_tools_are_absent_when_master_feature_is_disabled() -> None:
    with patch.dict(
        os.environ,
        {"GVISOR_APP_RESOURCE_URL": "https://sandbox.example", "GVISOR_APP_DEV_TOKEN": "secret"},
        clear=True,
    ):
        app = server.create_app()
    names = {tool.name for tool in app._tool_manager.list_tools()}
    assert "list_public_apps" not in names
    assert "expose_sandbox_app" not in names
    assert "deploy_sandbox_app" not in names


def test_public_app_tools_follow_subfeature_flags() -> None:
    with patch.dict(
        os.environ,
        {
            "GVISOR_APP_RESOURCE_URL": "https://sandbox.example",
            "GVISOR_APP_DEV_TOKEN": "secret",
            "GVISOR_APP_PUBLIC_APPS_ENABLED": "true",
            "GVISOR_APP_PUBLIC_APP_PREVIEWS_ENABLED": "true",
            "GVISOR_APP_PUBLIC_APP_DEPLOYMENTS_ENABLED": "false",
        },
        clear=True,
    ):
        app = server.create_app()
    names = {tool.name for tool in app._tool_manager.list_tools()}
    assert "list_public_apps" in names
    assert "expose_sandbox_app" in names
    assert "disable_sandbox_app" in names
    assert "deploy_sandbox_app" not in names
    assert "delete_deployed_app" not in names

    with patch.dict(
        os.environ,
        {
            "GVISOR_APP_RESOURCE_URL": "https://sandbox.example",
            "GVISOR_APP_DEV_TOKEN": "secret",
            "GVISOR_APP_PUBLIC_APPS_ENABLED": "true",
            "GVISOR_APP_PUBLIC_APP_PREVIEWS_ENABLED": "false",
            "GVISOR_APP_PUBLIC_APP_DEPLOYMENTS_ENABLED": "true",
            "GVISOR_APP_PUBLIC_APP_SCALING_ENABLED": "true",
        },
        clear=True,
    ):
        app = server.create_app()
    names = {tool.name for tool in app._tool_manager.list_tools()}
    assert "list_public_apps" in names
    assert "expose_sandbox_app" not in names
    assert "disable_sandbox_app" not in names
    assert "deploy_sandbox_app" in names
    assert "delete_deployed_app" in names
    assert "scale_deployed_app" in names


def test_process_supervisor_restarts_a_marked_application_release() -> None:
    assert "VIZPAGE_APP_START_COMMAND_B64" in PROCESS_SUPERVISOR_SCRIPT
    assert "VIZPAGE_APP_RELEASE_SHA256" in PROCESS_SUPERVISOR_SCRIPT
    assert "SANDBOX_STORAGE_ENDPOINT" in PROCESS_SUPERVISOR_SCRIPT
    assert ".vizpage-release-${VIZPAGE_APP_RELEASE:-missing}.ready" in PROCESS_SUPERVISOR_SCRIPT
    assert ".vizpage-app.pid" in PROCESS_SUPERVISOR_SCRIPT
    assert "requirements.txt" in PROCESS_SUPERVISOR_SCRIPT
    assert ".vizpage-deps" in PROCESS_SUPERVISOR_SCRIPT
    assert "PYTHONPATH" in PROCESS_SUPERVISOR_SCRIPT
