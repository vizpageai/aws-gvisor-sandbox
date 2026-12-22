from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from gvisor_chatgpt_app.app_exposure import (
    APP_PAUSED_ANNOTATION,
    ROUTE_ALWAYS_ON_ANNOTATION,
    ROUTE_DEPLOYMENT_ANNOTATION,
    ROUTE_HOSTNAME_ANNOTATION,
    ROUTE_IDLE_SECONDS_ANNOTATION,
    ROUTE_LAST_REQUEST_ANNOTATION,
    ROUTE_MIN_REPLICAS_ANNOTATION,
)
from gvisor_chatgpt_app.app_router import AppNotFound, AppPaused, AppRouter, create_router_app

PUBLIC_ID = "0123456789abcdef"
HOST = f"shop-{PUBLIC_ID}.apps.example.com"


def _service(*, hostname: str = HOST, always_on: bool = False, last_request: int | None = None) -> Any:
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name=f"gvs-app-{PUBLIC_ID}",
            namespace="tenant-a",
            annotations={
                ROUTE_HOSTNAME_ANNOTATION: hostname,
                ROUTE_DEPLOYMENT_ANNOTATION: "cgpt-a-app-0123",
                ROUTE_ALWAYS_ON_ANNOTATION: "true" if always_on else "false",
                ROUTE_MIN_REPLICAS_ANNOTATION: "2",
                ROUTE_IDLE_SECONDS_ANNOTATION: "900",
                ROUTE_LAST_REQUEST_ANNOTATION: str(last_request if last_request is not None else int(time.time())),
            },
        ),
        spec=SimpleNamespace(ports=[SimpleNamespace(port=3000)]),
    )


def _deployment(replicas: int, ready: int, annotations: dict[str, str] | None = None) -> Any:
    return SimpleNamespace(
        metadata=SimpleNamespace(annotations=annotations or {}),
        spec=SimpleNamespace(replicas=replicas),
        status=SimpleNamespace(ready_replicas=ready),
    )


def _router(service: Any) -> tuple[AppRouter, MagicMock, MagicMock]:
    core, apps = MagicMock(), MagicMock()
    core.list_service_for_all_namespaces.return_value = SimpleNamespace(items=[service])
    return AppRouter(core, apps, domain="apps.example.com", wake_timeout_seconds=5), core, apps


def test_only_app_hostnames_under_the_domain_are_routed() -> None:
    router, _, _ = _router(_service())
    assert router.public_id_for_host(HOST) == PUBLIC_ID
    assert router.public_id_for_host(HOST.upper() + ":443") == PUBLIC_ID
    assert router.public_id_for_host(f"shop-{PUBLIC_ID}.evil.example") is None
    assert router.public_id_for_host("apps.example.com") is None
    assert router.public_id_for_host("10.42.1.7:8080") is None


def test_hostname_must_match_the_service_exactly() -> None:
    router, _, _ = _router(_service(hostname=f"other-{PUBLIC_ID}.apps.example.com"))
    with pytest.raises(AppNotFound):
        asyncio.run(router.resolve(HOST))


def test_sleeping_app_wakes_to_its_minimum_and_records_the_wake_first() -> None:
    router, core, apps = _router(_service())
    apps.read_namespaced_deployment.side_effect = [_deployment(0, 0), _deployment(2, 0), _deployment(2, 1)]

    async def run() -> bool:
        route = await router.resolve(HOST)
        with patch.object(router, "_wait_for_port", new=AsyncMock()), patch("asyncio.sleep", new=AsyncMock()):
            return await router.ensure_awake(route)

    assert asyncio.run(run()) is True
    apps.patch_namespaced_deployment_scale.assert_called_once_with(
        "cgpt-a-app-0123", "tenant-a", {"spec": {"replicas": 2}}
    )
    core.patch_namespaced_service.assert_called_once()
    assert ROUTE_LAST_REQUEST_ANNOTATION in core.patch_namespaced_service.call_args.args[2]["metadata"]["annotations"]


def test_paused_app_is_not_woken() -> None:
    router, _, apps = _router(_service())
    apps.read_namespaced_deployment.return_value = _deployment(0, 0, {APP_PAUSED_ANNOTATION: "credit"})

    async def run() -> None:
        await router.ensure_awake(await router.resolve(HOST))

    with pytest.raises(AppPaused):
        asyncio.run(run())
    apps.patch_namespaced_deployment_scale.assert_not_called()


def test_idle_apps_sleep_but_always_on_and_recent_apps_do_not() -> None:
    idle = _service(last_request=int(time.time()) - 901)
    recent = _service(last_request=int(time.time()) - 60)
    pinned = _service(always_on=True, last_request=0)
    recent.metadata.name, pinned.metadata.name = "recent", "pinned"
    core, apps = MagicMock(), MagicMock()
    core.list_service_for_all_namespaces.return_value = SimpleNamespace(items=[idle, recent, pinned])
    apps.read_namespaced_deployment_scale.return_value = SimpleNamespace(spec=SimpleNamespace(replicas=1))
    router = AppRouter(core, apps, domain="apps.example.com")

    slept = asyncio.run(router.reap_idle())

    assert slept == ["tenant-a/cgpt-a-app-0123"]
    apps.patch_namespaced_deployment_scale.assert_called_once_with(
        "cgpt-a-app-0123", "tenant-a", {"spec": {"replicas": 0}}
    )


def test_requests_are_forwarded_with_the_original_host() -> None:
    from starlette.testclient import TestClient

    router, _, apps = _router(_service())
    apps.read_namespaced_deployment.return_value = _deployment(1, 1)
    seen: dict[str, Any] = {}

    async def upstream(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["host"] = request.headers["host"]
        seen["body"] = await request.aread()
        async def body() -> Any:
            # A real upstream streams its body; bytes content is pre-read by httpx.
            yield b"crea"
            yield b"ted"

        return httpx.Response(201, headers={"x-app": "yes"}, content=body())

    app = create_router_app(router, httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    with TestClient(app) as client:
        response = client.post("/orders?x=1", content=b"payload", headers={"host": HOST})
        health = client.get("/healthz", headers={"host": "10.42.1.7:8080"})
        missing = client.get("/", headers={"host": f"nope-{'f' * 16}.apps.example.com"})

    assert response.status_code == 201
    assert response.content == b"created"
    assert response.headers["x-app"] == "yes"
    assert seen["url"] == f"http://gvs-app-{PUBLIC_ID}.tenant-a.svc.cluster.local:3000/orders?x=1"
    assert seen["host"] == HOST
    assert seen["body"] == b"payload"
    assert health.status_code == 200
    assert missing.status_code == 404
