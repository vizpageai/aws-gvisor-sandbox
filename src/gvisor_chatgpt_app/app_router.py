"""Shared HTTPS front door for published app copies.

Every routed app copy is reached through one wildcard load-balancer rule for
``*.<public app domain>`` that sends traffic here. The router:

* maps the request's hostname to the app's Service (by the public ID that is
  part of every app hostname, confirmed against the Service's hostname
  annotation),
* wakes a sleeping copy (zero replicas) and holds the request until it is
  ready,
* records the time of the last request, and
* puts copies that are not always on back to sleep after the idle timeout.

It holds no AWS credentials and its Kubernetes role can only read Services and
Deployments and change Service annotations and Deployment scale.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Any

from .app_exposure import (
    APP_PAUSED_ANNOTATION,
    PUBLIC_APP_LABEL,
    ROUTE_ALWAYS_ON_ANNOTATION,
    ROUTE_DEPLOYMENT_ANNOTATION,
    ROUTE_HOSTNAME_ANNOTATION,
    ROUTE_IDLE_SECONDS_ANNOTATION,
    ROUTE_LAST_REQUEST_ANNOTATION,
    ROUTE_MIN_REPLICAS_ANNOTATION,
    ROUTED_LABEL,
)

LOGGER = logging.getLogger(__name__)
HOST_RE = re.compile(r"(?P<name>[a-z0-9](?:[-a-z0-9]*[a-z0-9])?)-(?P<public_id>[a-f0-9]{16})")
HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "host",
    }
)


class AppNotFound(Exception):
    pass


class AppPaused(Exception):
    pass


class AppWakeTimeout(Exception):
    pass


@dataclass(frozen=True)
class Route:
    namespace: str
    service: str
    deployment: str
    port: int
    hostname: str
    always_on: bool
    min_replicas: int
    idle_seconds: int
    last_request: int

    @property
    def key(self) -> tuple[str, str]:
        return (self.namespace, self.service)

    @property
    def upstream(self) -> str:
        return f"http://{self.service}.{self.namespace}.svc.cluster.local:{self.port}"


def route_from_service(service: Any) -> Route | None:
    metadata = service.metadata
    annotations = dict(metadata.annotations or {})
    hostname = annotations.get(ROUTE_HOSTNAME_ANNOTATION)
    deployment = annotations.get(ROUTE_DEPLOYMENT_ANNOTATION)
    ports = list(service.spec.ports or []) if service.spec else []
    if not hostname or not deployment or not ports:
        return None
    try:
        return Route(
            namespace=metadata.namespace,
            service=metadata.name,
            deployment=deployment,
            port=int(ports[0].port),
            hostname=hostname,
            always_on=annotations.get(ROUTE_ALWAYS_ON_ANNOTATION, "true") == "true",
            min_replicas=max(1, min(20, int(annotations.get(ROUTE_MIN_REPLICAS_ANNOTATION, "1")))),
            idle_seconds=max(60, int(annotations.get(ROUTE_IDLE_SECONDS_ANNOTATION, "900"))),
            last_request=int(annotations.get(ROUTE_LAST_REQUEST_ANNOTATION, "0")),
        )
    except ValueError:
        return None


class AppRouter:
    """Kubernetes-facing state of the router; the HTTP layer lives in ``create_router_app``."""

    def __init__(
        self,
        core: Any,
        apps: Any,
        *,
        domain: str,
        wake_timeout_seconds: float = 120.0,
        cache_seconds: float = 15.0,
    ) -> None:
        self.core = core
        self.apps = apps
        self.domain = domain.strip(". ").lower()
        self.wake_timeout_seconds = wake_timeout_seconds
        self.cache_seconds = cache_seconds
        self._routes: dict[str, tuple[float, Route]] = {}
        self._awake_until: dict[tuple[str, str], float] = {}
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._activity: dict[tuple[str, str], int] = {}
        self._flushed: dict[tuple[str, str], int] = {}

    def public_id_for_host(self, host: str) -> str | None:
        host = host.split(":", 1)[0].strip().lower().rstrip(".")
        suffix = "." + self.domain
        if not host.endswith(suffix):
            return None
        match = HOST_RE.fullmatch(host[: -len(suffix)])
        return match.group("public_id") if match else None

    async def resolve(self, host: str) -> Route:
        host = host.split(":", 1)[0].strip().lower().rstrip(".")
        cached = self._routes.get(host)
        now = time.monotonic()
        if cached and cached[0] > now:
            return cached[1]
        public_id = self.public_id_for_host(host)
        if public_id is None:
            raise AppNotFound(host)
        services = await asyncio.to_thread(
            self.core.list_service_for_all_namespaces,
            label_selector=f"{PUBLIC_APP_LABEL}={public_id},{ROUTED_LABEL}=true",
        )
        routes = [route for route in map(route_from_service, services.items) if route and route.hostname == host]
        if len(routes) != 1:
            raise AppNotFound(host)
        self._routes[host] = (now + self.cache_seconds, routes[0])
        return routes[0]

    def record_activity(self, route: Route) -> None:
        self._activity[route.key] = int(time.time())

    async def _write_last_request(self, namespace: str, service: str, when: int) -> None:
        await asyncio.to_thread(
            self.core.patch_namespaced_service,
            service,
            namespace,
            {"metadata": {"annotations": {ROUTE_LAST_REQUEST_ANNOTATION: str(when)}}},
        )
        self._flushed[(namespace, service)] = when

    async def flush_activity(self) -> None:
        for key, when in list(self._activity.items()):
            if self._flushed.get(key, 0) >= when:
                continue
            try:
                await self._write_last_request(key[0], key[1], when)
            except Exception as exc:
                if getattr(exc, "status", None) == 404:
                    self._activity.pop(key, None)
                    continue
                LOGGER.warning("could not record activity for %s/%s: %s", key[0], key[1], exc)

    async def ensure_awake(self, route: Route) -> bool:
        """Make sure at least one copy is ready; return True when this call woke it."""

        if self._awake_until.get(route.key, 0) > time.monotonic():
            return False
        lock = self._locks.setdefault(route.key, asyncio.Lock())
        async with lock:
            if self._awake_until.get(route.key, 0) > time.monotonic():
                return False
            deployment = await asyncio.to_thread(
                self.apps.read_namespaced_deployment, route.deployment, route.namespace
            )
            annotations = dict(deployment.metadata.annotations or {})
            woke = False
            if not deployment.spec.replicas:
                if annotations.get(APP_PAUSED_ANNOTATION):
                    raise AppPaused(annotations[APP_PAUSED_ANNOTATION])
                # Record the wake before scaling so no router puts it straight back to sleep.
                now = int(time.time())
                self._activity[route.key] = now
                await self._write_last_request(route.namespace, route.service, now)
                await asyncio.to_thread(
                    self.apps.patch_namespaced_deployment_scale,
                    route.deployment,
                    route.namespace,
                    {"spec": {"replicas": route.min_replicas}},
                )
                LOGGER.info("woke app %s/%s", route.namespace, route.deployment)
                woke = True
            elif (deployment.status.ready_replicas or 0) > 0:
                self._awake_until[route.key] = time.monotonic() + 5
                return False
            deadline = time.monotonic() + self.wake_timeout_seconds
            while time.monotonic() < deadline:
                await asyncio.sleep(1)
                deployment = await asyncio.to_thread(
                    self.apps.read_namespaced_deployment, route.deployment, route.namespace
                )
                if (deployment.status.ready_replicas or 0) > 0:
                    await self._wait_for_port(route, deadline)
                    self._awake_until[route.key] = time.monotonic() + 5
                    return woke
            raise AppWakeTimeout(route.deployment)

    async def _wait_for_port(self, route: Route, deadline: float) -> None:
        """Endpoints trail readiness by a moment; connect before forwarding a request body."""

        host = f"{route.service}.{route.namespace}.svc.cluster.local"
        while time.monotonic() < deadline:
            try:
                _, writer = await asyncio.wait_for(asyncio.open_connection(host, route.port), timeout=2)
            except (OSError, asyncio.TimeoutError):
                await asyncio.sleep(0.5)
                continue
            writer.close()
            return

    async def reap_idle(self) -> list[str]:
        """Scale idle copies that are not always on down to zero."""

        services = await asyncio.to_thread(
            self.core.list_service_for_all_namespaces, label_selector=f"{ROUTED_LABEL}=true"
        )
        now = int(time.time())
        slept: list[str] = []
        for service in services.items:
            route = route_from_service(service)
            if route is None or route.always_on:
                continue
            last = max(route.last_request, self._activity.get(route.key, 0))
            if now - last < route.idle_seconds:
                continue
            try:
                scale = await asyncio.to_thread(
                    self.apps.read_namespaced_deployment_scale, route.deployment, route.namespace
                )
                if not scale.spec.replicas:
                    continue
                await asyncio.to_thread(
                    self.apps.patch_namespaced_deployment_scale,
                    route.deployment,
                    route.namespace,
                    {"spec": {"replicas": 0}},
                )
            except Exception as exc:
                if getattr(exc, "status", None) != 404:
                    LOGGER.warning("could not put %s/%s to sleep: %s", route.namespace, route.deployment, exc)
                continue
            self._awake_until.pop(route.key, None)
            slept.append(f"{route.namespace}/{route.deployment}")
            LOGGER.info("app %s/%s went to sleep after %ss idle", route.namespace, route.deployment, now - last)
        return slept


def _status_page(status: int, title: str, detail: str) -> Any:
    from starlette.responses import HTMLResponse

    body = (
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        f"<title>{title}</title><body style='font:16px system-ui;margin:15vh auto;max-width:32rem;padding:0 1rem'>"
        f"<h1 style='font-size:1.4rem'>{title}</h1><p>{detail}</p></body>"
    )
    headers = {"Retry-After": "10"} if status in (503, 504) else None
    return HTMLResponse(body, status_code=status, headers=headers)


def create_router_app(router: AppRouter, client: Any | None = None) -> Any:
    import httpx
    from starlette.applications import Starlette
    from starlette.background import BackgroundTask
    from starlette.requests import Request
    from starlette.responses import PlainTextResponse, StreamingResponse
    from starlette.routing import Route as StarletteRoute

    upstream_client = client or httpx.AsyncClient(
        timeout=httpx.Timeout(connect=10.0, read=300.0, write=300.0, pool=10.0),
        follow_redirects=False,
        limits=httpx.Limits(max_connections=1000, max_keepalive_connections=200),
    )

    async def handle(request: Request) -> Any:
        host = request.headers.get("host", "")
        if router.public_id_for_host(host) is None:
            if request.url.path == "/healthz":
                return PlainTextResponse("ok")
            return PlainTextResponse("not found", status_code=404)
        if request.headers.get("upgrade"):
            return _status_page(501, "WebSockets are not supported", "This app host does not support WebSockets yet.")
        try:
            route = await router.resolve(host)
        except AppNotFound:
            return _status_page(404, "App not found", "No published app uses this address.")
        router.record_activity(route)
        try:
            await router.ensure_awake(route)
        except AppPaused:
            return _status_page(
                503, "App paused", "This app is paused because its owner's compute credit ran out."
            )
        except AppWakeTimeout:
            return _status_page(504, "App is still starting", "The app did not start in time. Try again shortly.")

        headers = [(name, value) for name, value in request.headers.items() if name.lower() not in HOP_BY_HOP]
        headers.append(("host", host))
        headers.append(("x-forwarded-host", host))
        if "x-forwarded-proto" not in request.headers:
            headers.append(("x-forwarded-proto", "https"))
        url = route.upstream + request.url.path + (f"?{request.url.query}" if request.url.query else "")
        upstream_request = upstream_client.build_request(
            request.method, url, headers=headers, content=request.stream()
        )
        try:
            response = await upstream_client.send(upstream_request, stream=True)
        except httpx.HTTPError as exc:
            LOGGER.warning("upstream %s failed: %s", route.deployment, exc)
            return _status_page(502, "App unavailable", "The app did not answer. Try again shortly.")
        response_headers = [
            (name, value) for name, value in response.headers.multi_items() if name.lower() not in HOP_BY_HOP
        ]
        streamed = StreamingResponse(
            response.aiter_raw(), status_code=response.status_code, background=BackgroundTask(response.aclose)
        )
        streamed.raw_headers = [(name.encode("latin-1"), value.encode("latin-1")) for name, value in response_headers]
        return streamed

    async def maintain() -> None:
        flush_every = 30
        reap_every = int(os.getenv("GVISOR_APP_ROUTER_REAP_SECONDS", "60"))
        last_reap = 0.0
        while True:
            await asyncio.sleep(flush_every)
            try:
                await router.flush_activity()
                if time.monotonic() - last_reap >= reap_every:
                    last_reap = time.monotonic()
                    await router.reap_idle()
            except Exception:
                LOGGER.exception("app router maintenance failed")

    @contextlib.asynccontextmanager
    async def lifespan(_app: Any) -> Any:
        task = asyncio.create_task(maintain())
        try:
            yield
        finally:
            task.cancel()
            await router.flush_activity()
            await upstream_client.aclose()

    methods = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
    return Starlette(routes=[StarletteRoute("/{path:path}", handle, methods=methods)], lifespan=lifespan)


def main() -> None:
    import uvicorn
    from kubernetes import client, config

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if os.getenv("KUBERNETES_SERVICE_HOST"):
        config.load_incluster_config()
    else:
        config.load_kube_config()
    router = AppRouter(
        client.CoreV1Api(),
        client.AppsV1Api(),
        domain=os.getenv("GVISOR_APP_PUBLIC_APP_DOMAIN", "apps.vizpageai.com"),
        wake_timeout_seconds=float(os.getenv("GVISOR_APP_ROUTER_WAKE_TIMEOUT_SECONDS", "120")),
    )
    uvicorn.run(
        create_router_app(router),
        host="0.0.0.0",
        port=int(os.getenv("GVISOR_APP_ROUTER_PORT", "8080")),
        proxy_headers=False,
        log_level="info",
    )


if __name__ == "__main__":
    main()
