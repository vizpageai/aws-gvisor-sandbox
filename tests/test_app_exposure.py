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


def _routed_app(**changes: object) -> PublicApp:
    from dataclasses import replace

    base = replace(
        _app(),
        kind="deployment",
        sandbox="app-111111111111",
        internal_sandbox=f"cgpt-{'a' * 24}-app-111111111111",
        size="0.1",
        always_on=False,
    )
    return replace(base, **changes)


def test_app_sizes_cap_every_plan_at_one_vcpu_except_advanced() -> None:
    from gvisor_chatgpt_app.app_exposure import APP_SIZES, app_rate_microusd_hour, authorize_app_size

    with patch.dict(os.environ, {}, clear=True):
        assert authorize_app_size(0.1, "free") == "0.1"
        assert authorize_app_size(1, "builder") == "1"
        with pytest.raises(PermissionError, match="Advanced plan allows up to 16"):
            authorize_app_size(2, "builder")
        assert authorize_app_size(16, "advanced") == "16"
        with pytest.raises(ValueError, match="cpu must be one of"):
            authorize_app_size(0.3, "advanced")
        # Billed on the reserved vCPU only: 0.1 vCPU is $0.008/hour, about $5.84 a month.
        assert app_rate_microusd_hour("0.1") == 8_000
        assert app_rate_microusd_hour("16") == 1_280_000
    small = APP_SIZES["0.1"]
    assert (small.cpu, small.memory, small.burst_cpu, small.burst_memory) == ("100m", "256Mi", "1", "2Gi")
    assert APP_SIZES["2"].burst_cpu is None


def test_legacy_app_records_stay_always_on_with_their_own_route() -> None:
    item = PublicAppStore._app(
        {
            "tenant_id": "a" * 24,
            "name": "old",
            "kind": "deployment",
            "sandbox": "app-1",
            "internal_sandbox": "cgpt-x-app-1",
            "namespace": "tenant-x",
            "public_id": "1" * 16,
            "port": 3000,
            "hostname": "old.apps.example.com",
        }
    )
    assert item.always_on is True
    assert item.routed is False


def test_routed_app_gets_router_metadata_and_no_dedicated_ingress() -> None:
    from gvisor_chatgpt_app.app_exposure import (
        ROUTE_ALWAYS_ON_ANNOTATION,
        ROUTE_DEPLOYMENT_ANNOTATION,
        ROUTE_HOSTNAME_ANNOTATION,
        ROUTED_LABEL,
    )

    core, networking, autoscaling = MagicMock(), MagicMock(), MagicMock()
    autoscaling.delete_namespaced_horizontal_pod_autoscaler.side_effect = type("E", (Exception,), {"status": 404})()
    resources = PublicAppResources(core, networking, autoscaling)
    with patch.dict(os.environ, {"GVISOR_APP_PUBLIC_APP_INGRESS_CIDRS": "10.0.0.0/16"}, clear=True):
        resources.apply(_routed_app())

    service = core.create_namespaced_service.call_args.args[1]
    assert service.metadata.labels[ROUTED_LABEL] == "true"
    assert service.metadata.annotations[ROUTE_HOSTNAME_ANNOTATION] == _app().hostname
    assert service.metadata.annotations[ROUTE_DEPLOYMENT_ANNOTATION].endswith("-app-111111111111")
    assert service.metadata.annotations[ROUTE_ALWAYS_ON_ANNOTATION] == "false"
    networking.create_namespaced_ingress.assert_not_called()
    autoscaling.create_namespaced_horizontal_pod_autoscaler.assert_not_called()


def test_autoscaled_app_gets_a_cpu_autoscaler_within_its_bounds() -> None:
    core, networking, autoscaling = MagicMock(), MagicMock(), MagicMock()
    resources = PublicAppResources(core, networking, autoscaling)
    with patch.dict(os.environ, {"GVISOR_APP_PUBLIC_APP_INGRESS_CIDRS": "10.0.0.0/16"}, clear=True):
        resources.apply(_routed_app(autoscale=True, min_replicas=1, max_replicas=4))

    autoscaler = autoscaling.create_namespaced_horizontal_pod_autoscaler.call_args.args[1]
    assert autoscaler.spec.scale_target_ref.name.endswith("-app-111111111111")
    assert (autoscaler.spec.min_replicas, autoscaler.spec.max_replicas) == (1, 4)
    assert autoscaler.spec.metrics[0].resource.target.average_utilization == 70


def test_routed_app_public_view_shows_size_sleep_and_price() -> None:
    with patch.dict(os.environ, {}, clear=True):
        view = _routed_app().public()
    assert view["cpu"] == 0.1
    assert view["burst"] == {"cpu": "1", "memory": "2Gi"}
    assert view["always_on"] is False
    assert view["sleeps_after_idle_minutes"] == 15
    assert view["price_per_copy_hour_usd"] == 0.008


def test_router_wildcard_route_ranks_after_per_app_routes() -> None:
    manifest = Path(__file__).parents[1] / "examples" / "chatgpt_app_k8s.yaml"
    documents = [item for item in yaml.safe_load_all(manifest.read_text(encoding="utf-8")) if item]
    ingress = next(
        item
        for item in documents
        if item.get("kind") == "Ingress" and item["metadata"]["name"] == "gvisor-app-router"
    )
    annotations = ingress["metadata"]["annotations"]
    assert annotations["alb.ingress.kubernetes.io/group.name"] == "gvisor-public"
    assert int(annotations["alb.ingress.kubernetes.io/group.order"]) > 0
    assert ingress["spec"]["rules"][0]["host"] == "*.apps.vizpageai.com"
    role = next(
        item for item in documents if item.get("kind") == "ClusterRole" and item["metadata"]["name"] == "gvisor-app-router"
    )
    granted = {(resource, verb) for rule in role["rules"] for resource in rule["resources"] for verb in rule["verbs"]}
    assert ("pods/exec", "create") not in granted
    assert ("secrets", "get") not in granted


def _app_pod(started: int, *, kind: str = "deployment") -> object:
    from datetime import datetime, timezone
    from types import SimpleNamespace

    return SimpleNamespace(
        metadata=SimpleNamespace(
            name="pod-1",
            namespace="tenant-a",
            deletion_timestamp=None,
            creation_timestamp=datetime.fromtimestamp(started, timezone.utc),
            labels={
                "gvisor-sandbox/owner": "a" * 24,
                "sandbox.platform/name": "cgpt-a-app-1",
                "gvisor-sandbox/rate-microusd-hour": "8000",
                "gvisor-sandbox/billing-plan": "builder",
                # Set when the app was first published, days ago.
                "gvisor-sandbox/billing-started": str(started - 5 * 86400),
                "gvisor-sandbox/public-app-kind": kind,
            },
        ),
        status=SimpleNamespace(phase="Running", start_time=datetime.fromtimestamp(started, timezone.utc)),
    )


def _meter(pod: object, funded: bool) -> tuple[MagicMock, MagicMock]:
    from types import SimpleNamespace

    core, apps, store = MagicMock(), MagicMock(), MagicMock()
    core.list_pod_for_all_namespaces.return_value = SimpleNamespace(items=[pod])
    store.consume.return_value = funded
    with (
        patch.object(server, "billing_enabled", return_value=True),
        patch.object(server, "_billing_store", return_value=store),
        patch("kubernetes.config.load_kube_config"),
        patch("kubernetes.client.CoreV1Api", return_value=core),
        patch("kubernetes.client.AppsV1Api", return_value=apps),
        patch.dict(os.environ, {}, clear=True),
    ):
        server._meter_running_sandboxes_once(int(time.time()))
    return store, apps


def test_woken_app_is_billed_from_its_wake_not_its_first_publish() -> None:
    woke = int(time.time()) - 120
    store, _ = _meter(_app_pod(woke), funded=True)
    assert store.consume.call_args.args[2] == woke


def test_app_out_of_credit_is_paused_so_the_router_cannot_wake_it() -> None:
    from gvisor_chatgpt_app.app_exposure import APP_PAUSED_ANNOTATION

    _, apps = _meter(_app_pod(int(time.time()) - 120), funded=False)
    patch_body = apps.patch_namespaced_deployment.call_args.args[2]
    assert patch_body["metadata"]["annotations"][APP_PAUSED_ANNOTATION] == "credit"
    apps.patch_namespaced_deployment_scale.assert_called_once()
