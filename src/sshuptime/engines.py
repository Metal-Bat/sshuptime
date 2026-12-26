"""Docker and Podman runtime strategies."""

import asyncio
import os
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any

from .config import SourceSettings
from .models import Resource
from .presentation import runtime_views
from .source_utils import docker_cpu, log_tail, memory_text, runtime_state, safe_json

DOCKER_SOCKET = Path("/var/run/docker.sock")
OBSERVE_WORKERS = 16
OBSERVE_BUDGET = 5.0


def observe_all[T, R](
    items: list[T], observe: Callable[[int, T], R], *, budget: float = OBSERVE_BUDGET
) -> list[R | None]:
    """Read per-container stats and logs in parallel, within a shared time budget.

    Items not reached in time yield None, so the inventory itself still appears.
    In-flight SDK calls are awaited; each is bounded by the request timeout.
    """
    if not items:
        return []
    with ThreadPoolExecutor(min(OBSERVE_WORKERS, len(items))) as pool:
        futures = [pool.submit(observe, i, item) for i, item in enumerate(items)]
        wait(futures, timeout=max(0.0, budget))
        pool.shutdown(wait=True, cancel_futures=True)
    return [None if future.cancelled() else future.result() for future in futures]


def podman_state(attrs: dict[str, Any]) -> str | None:
    """Read state from list output (text) or inspect output (an object)."""
    state = attrs.get("State")
    return state.get("Status") if isinstance(state, dict) else state


def podman_usage(stats: dict[str, Any]) -> tuple[float, float | None]:
    """Read CPU and memory from Podman's response, which nests them in Stats."""
    reports = stats.get("Stats")
    if isinstance(reports, list):
        stats = reports[0] if reports else {}
    memory = stats.get("MemUsage")
    return (
        float(stats.get("CPU", 0) or 0),
        memory if isinstance(memory, (int, float)) else None,
    )


class DockerCollector:
    """Read Docker resources through the blocking SDK in a worker thread."""

    name = "Docker"

    def __init__(self, settings: SourceSettings | None = None) -> None:
        self.settings = settings or SourceSettings()
        self.views = runtime_views("Containers", "Networks", "Volumes")

    def _observe(self, index: int, item: Any) -> tuple[float, float | None, list[str]]:
        """Read one container's CPU, memory, and log tail."""
        from docker.errors import DockerException

        cpu, mem, logs = 0.0, None, []
        if runtime_state(item.status) == "running":
            try:
                stats = item.stats(stream=False)
                cpu = docker_cpu(stats)
                mem = (stats.get("memory_stats") or {}).get("usage")
            except DockerException, OSError:
                pass
        if index < self.settings.max_log_items:
            try:
                logs = log_tail(
                    item.logs(tail=self.settings.log_lines, timestamps=True),
                    lines=self.settings.log_lines,
                    max_bytes=self.settings.log_bytes,
                )
            except DockerException, OSError:
                pass
        return cpu, mem, logs

    def collect_sync(self) -> dict[str, list[Resource]] | None:
        """Read Docker inventory once, or return None when Docker is not present."""
        import docker
        from docker.errors import DockerException

        try:
            client = docker.from_env(timeout=self.settings.request_timeout)
        except DockerException:
            if not os.environ.get("DOCKER_HOST") and not DOCKER_SOCKET.exists():
                return None
            raise
        try:
            client.ping()
            containers: list[Resource] = []
            items = client.containers.list(all=True)
            for item, observed in zip(items, observe_all(items, self._observe)):
                cpu, mem, logs = observed or (0.0, None, [])
                attrs = item.attrs or {}
                state = runtime_state(
                    item.status or (attrs.get("State") or {}).get("Status")
                )
                containers.append(
                    Resource(
                        id=item.id,
                        name=item.name,
                        state=state,
                        cpu=cpu,
                        memory=memory_text(mem),
                        info=str((attrs.get("Config") or {}).get("Image") or ""),
                        manifest=safe_json(attrs),
                        logs=logs,
                    )
                )
            networks = [
                Resource(
                    id=n.id,
                    name=n.name,
                    state="active",
                    info=str((n.attrs or {}).get("Driver") or ""),
                    manifest=safe_json(n.attrs or {}),
                )
                for n in client.networks.list()
            ]
            volumes = [
                Resource(
                    id=v.name,
                    name=v.name,
                    state="mounted",
                    info=str((v.attrs or {}).get("Driver") or ""),
                    manifest=safe_json(v.attrs or {}),
                )
                for v in client.volumes.list()
            ]
            return {"Containers": containers, "Networks": networks, "Volumes": volumes}
        finally:
            client.close()

    async def collect(self) -> dict[str, list[Resource]] | None:
        """Run the blocking Docker SDK without blocking Textual."""
        return await asyncio.to_thread(self.collect_sync)


class PodmanCollector:
    """Read rootless or system Podman resources through its local socket."""

    name = "Podman"

    def __init__(
        self, socket_path: str | None = None, settings: SourceSettings | None = None
    ) -> None:
        self.settings = settings or SourceSettings()
        self.views = runtime_views("Containers", "Networks", "Volumes")
        socket_path = socket_path or self.settings.podman_socket
        candidates = (
            [socket_path]
            if socket_path
            else [
                os.environ.get("PODMAN_SOCKET"),
                f"/run/user/{os.getuid()}/podman/podman.sock",
                "/run/podman/podman.sock",
            ]
        )
        self.socket_path = next((p for p in candidates if p and Path(p).exists()), None)

    def _observe(self, index: int, item: Any) -> tuple[float, float | None, list[str]]:
        """Read one container's CPU, memory, and log tail."""
        cpu, mem, logs = 0.0, None, []
        if runtime_state(podman_state(item.attrs or {})) == "running":
            try:
                cpu, mem = podman_usage(item.stats(stream=False, decode=True))
            except Exception:  # noqa: BLE001,S110 - optional per-item observation  # nosec B110
                pass
        if index < self.settings.max_log_items:
            try:
                payload = item.logs(tail=self.settings.log_lines, timestamps=True)
                logs = log_tail(
                    # podman-py yields frames even when streaming is off.
                    payload if isinstance(payload, bytes) else b"".join(payload),
                    lines=self.settings.log_lines,
                    max_bytes=self.settings.log_bytes,
                )
            except Exception:  # noqa: BLE001,S110 - log permissions/drivers vary  # nosec B110
                pass
        return cpu, mem, logs

    def collect_sync(self) -> dict[str, list[Resource]] | None:
        """Read Podman inventory or report a missing socket."""
        if not self.socket_path:
            return None
        from podman import PodmanClient

        with PodmanClient(
            base_url=f"unix://{self.socket_path}", timeout=self.settings.request_timeout
        ) as client:
            client.ping()
            containers = []
            items = client.containers.list(all=True, sparse=True)
            for item, observed in zip(items, observe_all(items, self._observe)):
                cpu, mem, logs = observed or (0.0, None, [])
                attrs = item.attrs or {}
                state = runtime_state(podman_state(attrs))
                containers.append(
                    Resource(
                        id=item.id,
                        name=item.name,
                        state=state,
                        cpu=cpu,
                        memory=memory_text(mem),
                        info=str(attrs.get("Image") or ""),
                        manifest=safe_json(attrs),
                        logs=logs,
                    )
                )
            networks = [
                Resource(
                    id=n.id,
                    name=n.name,
                    state="active",
                    manifest=safe_json(n.attrs or {}),
                )
                for n in client.networks.list()
            ]
            volumes = [
                Resource(
                    id=v.name,
                    name=v.name,
                    state="mounted",
                    manifest=safe_json(v.attrs or {}),
                )
                for v in client.volumes.list()
            ]
            return {"Containers": containers, "Networks": networks, "Volumes": volumes}

    async def collect(self) -> dict[str, list[Resource]] | None:
        """Run the blocking Podman SDK without blocking Textual."""
        return await asyncio.to_thread(self.collect_sync)
