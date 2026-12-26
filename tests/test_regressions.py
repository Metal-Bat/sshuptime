"""Regressions for source isolation, redaction, and dashboard continuity."""

import asyncio
import json
import struct
import threading
import time
from types import SimpleNamespace as Obj
from typing import Any, cast

import pytest
from textual.widgets import DataTable, TabbedContent

from sshuptime import engines, live
from sshuptime.app import UptimeApp
from sshuptime.cron import CronCollector, parse_crontab
from sshuptime.engines import DockerCollector, PodmanCollector, observe_all
from sshuptime.kubernetes import KubernetesCollector
from sshuptime.live import LiveCollector, SystemCollector
from sshuptime.models import Resource, Snapshot
from sshuptime.source_utils import redact_text, safe_json

SAMPLE = "example-value"


def test_podman_list_output_with_real_sdk_containers(tmp_path, monkeypatch):
    import podman
    from podman.domain.containers import Container

    socket = tmp_path / "podman.sock"
    socket.touch()

    class Api:
        def get(self, url, **kwargs):
            if "stats" in url:
                report = {"CPU": 37.5, "MemUsage": 104857600}
                content = json.dumps({"Error": None, "Stats": [report]}).encode()
            else:
                content = b"".join(
                    struct.pack(">BxxxL", 1, len(line)) + line
                    for line in (b"first\n", b"second\n")
                )
            return Obj(content=content, raise_for_status=lambda: None)

    # The list endpoint returns State as text, unlike inspect.
    attrs = {"Id": "x", "Names": ["api"], "State": "running", "Image": "api:v1"}

    class Client:
        containers = Obj(
            list=lambda **kwargs: [Container(attrs=attrs, client=cast(Any, Api()))]
        )
        networks = Obj(list=list)
        volumes = Obj(list=list)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def ping(self):
            return True

    monkeypatch.setattr(podman, "PodmanClient", lambda **kwargs: Client())
    result = PodmanCollector(str(socket)).collect_sync()
    assert result is not None
    row = result["Containers"][0]
    assert (row.name, row.state, row.cpu, row.memory) == (
        "api",
        "running",
        37.5,
        "100 MiB",
    )
    assert row.logs == ["first", "second"]


def test_container_observations_are_parallel_ordered_and_bounded():
    def slow(index, item):
        time.sleep(0.2)
        return item

    started = time.monotonic()
    assert observe_all(list(range(12)), slow) == list(range(12))
    assert time.monotonic() - started < 1.5
    late = observe_all(list(range(100)), slow, budget=0.05)
    assert len(late) == 100
    assert late[-1] is None


@pytest.mark.asyncio
async def test_slow_source_does_not_block_host_or_overlap(monkeypatch):
    monkeypatch.setattr(live, "SOURCE_DEADLINE", 0.1)
    release = threading.Event()
    calls = []

    class Slow:
        name = "Slow"
        views = {}  # noqa: RUF012

        def work(self):
            calls.append(1)
            release.wait(10)
            return {"Containers": [Resource(id="1", name="api", state="running")]}

        async def collect(self):
            return await asyncio.to_thread(self.work)

    collector = LiveCollector(strategies=(Slow(),))
    try:
        first = await collector.snapshot()
        assert first.inventory["System"]["Processes"]
        assert "STALE: Slow" in first.host
        await collector.snapshot()
        assert len(calls) == 1
    finally:
        release.set()
    monkeypatch.setattr(live, "SOURCE_DEADLINE", 5)
    recovered = await collector.snapshot()
    assert recovered.inventory["Slow"]["Containers"][0].name == "api"
    assert len(calls) == 1


def test_missing_docker_is_omitted_but_a_broken_engine_is_reported(
    tmp_path, monkeypatch
):
    import docker
    from docker.errors import DockerException

    def fail(**kwargs):
        raise DockerException("no connection")

    monkeypatch.setattr(docker, "from_env", fail)
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setattr(engines, "DOCKER_SOCKET", tmp_path / "docker.sock")
    assert DockerCollector().collect_sync() is None
    (tmp_path / "docker.sock").touch()
    with pytest.raises(DockerException):
        DockerCollector().collect_sync()


@pytest.mark.parametrize(
    "text",
    [
        f"app --password={SAMPLE}",
        f"app --db-password {SAMPLE} --verbose",
        f"DB_PASSWORD='{SAMPLE}' app",
        f"curl -H 'Authorization: Bearer {SAMPLE}' host",
        f"psql postgres://app:{SAMPLE}@db/prod",
        f"app --api-key={SAMPLE}",
    ],
)
def test_inline_credentials_are_redacted(text):
    result = redact_text(text)
    assert SAMPLE not in result
    assert "<redacted>" in result


def test_manifest_redaction_covers_keys_arguments_and_embedded_json():
    applied = {
        "spec": {"containers": [{"env": [{"name": "DB_PASSWORD", "value": SAMPLE}]}]}
    }
    manifest = {
        "api_key": SAMPLE,
        "Authorization": f"Bearer {SAMPLE}",
        "Cmd": ["app", "--token", SAMPLE, "--port", "80"],
        "annotations": {"last-applied-configuration": json.dumps(applied)},
        "image": "app:v1",
    }
    result = safe_json(manifest)
    assert SAMPLE not in json.dumps(result)
    assert result["Cmd"][-2:] == ["--port", "80"]
    assert result["image"] == "app:v1"


def test_redaction_leaves_ordinary_text_and_stays_fast():
    for text in ("/usr/bin/backup --fast", "tcp://0.0.0.0:80", "Failed to start"):
        assert redact_text(text) == text
    started = time.monotonic()
    for unit in ("a", "-", "token", "--a", "://"):
        redact_text(unit * (100_000 // len(unit)))
    assert time.monotonic() - started < 2


@pytest.mark.asyncio
async def test_cron_redacts_after_matching_history(monkeypatch):
    from sshuptime import cron

    command = f"/bin/job --password={SAMPLE}"
    monkeypatch.setattr(
        cron,
        "read_system_jobs",
        lambda: (
            parse_crontab(f"@midnight root {command}", "/etc/crontab", system=True),
            set(),
        ),
    )

    async def no_crontab(self):
        return None

    async def journal(self):
        entry = {"MESSAGE": f"(root) CMD ({command})", "__REALTIME_TIMESTAMP": "1"}
        return json.dumps(entry).encode(), None

    monkeypatch.setattr(CronCollector, "_user_crontab", no_crontab)
    monkeypatch.setattr(CronCollector, "_journal_history", journal)
    (job,) = await CronCollector().collect()
    assert job.manifest["schedule"] == "@midnight"
    assert job.manifest["last_run"] != "—"
    assert SAMPLE not in job.model_dump_json()


@pytest.mark.asyncio
async def test_multi_container_pod_logs_name_each_container():
    class Api:
        async def read_namespaced_pod_log(self, name, namespace, **kwargs):
            container = kwargs.get("container")
            if container is None:
                raise ValueError("a container name must be specified")
            if container == "broken":
                raise ValueError("waiting to start")
            return f"{container} ready\n"

    pod = Obj(
        metadata=Obj(name="api", namespace="prod"),
        spec=Obj(containers=[Obj(name=n) for n in ("app", "broken", "proxy")]),
    )
    logs = await KubernetesCollector()._pod_logs(Api(), pod)
    assert logs == ["[app] app ready", "[proxy] proxy ready"]
    pod.spec.containers = [Obj(name="app")]
    assert await KubernetesCollector()._pod_logs(Api(), pod) == ["app ready"]


@pytest.mark.asyncio
async def test_unknown_service_status_is_not_an_all_clear(monkeypatch):
    system = SystemCollector()

    async def unknown():
        return None

    async def empty():
        return []

    monkeypatch.setattr(system, "_read_services", unknown)
    monkeypatch.setattr(system, "_read_journal", empty)
    monkeypatch.setattr(system.cron, "collect", empty)
    _, inventory = await system.collect()
    assert [row.id for row in inventory["Errors"]] == ["services-unavailable"]


@pytest.mark.asyncio
async def test_state_change_during_outage_is_reported_on_recovery():
    class Runtime:
        name = "Docker"
        views = {}  # noqa: RUF012
        state = "running"
        down = False

        async def collect(self):
            if self.down:
                raise ConnectionError("engine down")
            return {"Containers": [Resource(id="1", name="api", state=self.state)]}

    runtime = Runtime()
    collector = LiveCollector(strategies=(runtime,))
    await collector.snapshot()
    runtime.down = True
    await collector.snapshot()
    await collector.snapshot()
    runtime.down, runtime.state = False, "crashed"
    recovered = await collector.snapshot()
    assert "Docker/Containers api: running → crashed" in recovered.events


async def settled(pilot, ready):
    """Wait for a condition instead of a fixed delay, then drain UI messages."""
    async with asyncio.timeout(15):
        while not ready():
            await pilot.pause(0.02)
    await pilot.pause(0.1)


@pytest.mark.asyncio
async def test_new_runtime_keeps_tabs_sort_selection_and_focus():
    def rows(*names):
        return [Resource(id=n, name=n, state="running") for n in names]

    kubernetes = {"Pods": rows("p1"), "Nodes": rows("n1", "n2", "n3")}

    class Source:
        inventory = {  # noqa: RUF012
            "System": {"Processes": rows("a")},
            "Kubernetes": kubernetes,
        }

        async def snapshot(self):
            return Snapshot(
                host="h", uptime="1h", cpu=1, memory=1, disk=1, inventory=self.inventory
            )

    source = Source()
    app = UptimeApp(source, interval=3600)
    async with app.run_test(size=(140, 45)) as pilot:
        await settled(pilot, lambda: app.last_success != "never" and not app.busy)
        tabs = app.query_one("#runtimes", TabbedContent)
        tabs.active = "runtime-1"
        tabs.query_one("#runtime-1").query(
            TabbedContent
        ).first().active = "category-1-1"
        await pilot.pause()
        view = app.views["Kubernetes", "Nodes"]
        view.sort_column, view.sort_descending = 0, True
        view.update_sort_headers()
        view.query_one(DataTable).focus()
        view.query_one(DataTable).move_cursor(row=1)
        view.query_one(TabbedContent).active = "resource-history"
        await pilot.pause()
        assert view.selected == "n2"

        source.inventory = {
            "System": {"Processes": rows("a")},
            "Docker": {"Containers": rows("d")},
            "Kubernetes": kubernetes,
        }
        app.action_refresh()
        await settled(pilot, lambda: len(app.topology) == 3 and not app.busy)
        assert tabs.active == "runtime-2"
        nested = tabs.query_one("#runtime-2").query(TabbedContent).first()
        assert nested.active == "category-2-1"
        rebuilt = app.views["Kubernetes", "Nodes"]
        assert rebuilt is not view
        assert rebuilt.selected == "n2"
        assert (rebuilt.sort_column, rebuilt.sort_descending) == (0, True)
        assert rebuilt.query_one(TabbedContent).active == "resource-history"
        assert rebuilt.query_one(DataTable).has_focus
