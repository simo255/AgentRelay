"""A new chat app needs one entry in core/apps.py and one adapter in acp/apps.py."""

import ast
import json
from pathlib import Path

import httpx
import pytest

import agentRelay
from agentRelay.acp import apps as gateway_apps
from agentRelay.acp.base import ChatAppAdapter
from agentRelay.acp.gateway import ACPGateway
from agentRelay.acp.sessions import ACPSessionStore
from agentRelay.core import apps
from agentRelay.core.agents import AGENTS
from agentRelay.ui import monitor

ADMIN = {"Authorization": "Bearer test-secret-token"}
SERVER = {"name": "zed-tools"}


class ZedTools:
    attach_timeout = 2

    def __init__(self):
        self.turns = []

    async def attach(self, turn):
        self.turns.append(turn)


class ZedApp(ChatAppAdapter):
    id = "zed"
    tools = ZedTools()

    def is_context(self, text):
        return text.startswith("<zed-rules>")

    def strip(self, text):
        return text.removeprefix("[zed] ")

    def connect(self, servers, access):
        return self.tools if SERVER in servers else None


@pytest.fixture
def zed(monkeypatch):
    app = apps.ChatApp("zed", "Zed Chat", "zed-client")
    monkeypatch.setitem(apps.OTHER_APPS, "zed", app)
    monkeypatch.setitem(apps._BY_CLIENT, "zed-client", "zed")
    monkeypatch.setitem(monitor.APPS, "zed", "Zed Chat")
    adapter = ZedApp()
    adapter.tools = ZedTools()
    monkeypatch.setattr(gateway_apps, "ADAPTERS", (*gateway_apps.ADAPTERS, adapter))
    return adapter


def test_every_app_has_one_adapter():
    ids = [adapter.id for adapter in gateway_apps.ADAPTERS]
    assert sorted(ids) == sorted([apps.HOME_APP.id, *apps.OTHER_APPS])
    # The home app is also an agent. The others are not: nobody can send them a message.
    assert apps.HOME_APP.id in AGENTS and not set(apps.OTHER_APPS) & set(AGENTS)


@pytest.mark.parametrize("info, expected", [
    ({"name": "openbot"}, "openbot"), ({"name": "openmausbot"}, None), ({"name": "other"}, None),
    ({"name": ["openbot"]}, None), ({}, None), (None, None), ("openbot", None),
])
def test_app_is_known_by_its_client_name(info, expected):
    assert apps.app_from_client(info) == expected


async def test_new_app_works_without_changing_the_gateway(zed, client, app_instance, tmp_path):
    out = []

    async def write(obj):
        out.append(obj)

    gateway = ACPGateway("http://testserver", "test-secret-token", "duet", 5,
                         ACPSessionStore(tmp_path / "s.json"), write_line=write)

    async def rpc(method, **params):
        await gateway.handle_message({"id": len(out) + 1, "method": method, "params": params},
                                     client)

    await rpc("initialize", clientInfo={"name": "zed-client"})
    await rpc("session/new", mcpServers=[SERVER])
    sid = out[-1]["result"]["sessionId"]
    await rpc("session/prompt", sessionId=sid, prompt=[
        {"type": "text", "text": "<zed-rules>private</zed-rules>"},
        {"type": "text", "text": "[zed] Hello"}])
    turn = gateway._inflight_prompts[sid]
    router = app_instance.state.router
    while not (tasks := await router.repository.list_tasks(agent_id="duet", status="pending")):
        assert not turn.done(), out
    await router.submit_task(tasks[0].id, "duet", "Hi")
    await turn

    assert (tasks[0].sender, tasks[0].instructions) == ("zed", "Hello")
    assert [t.task_id for t in zed.tools.turns] == [tasks[0].id]
    assert "test-secret-token" not in repr(zed.tools.turns)
    assert "Hi" in json.dumps(out)
    page = await client.get("/ui/partials/exchanges", auth=("test-ui-user", "test-admin-password"))
    assert "Zed Chat" in page.text


async def test_unknown_app_is_refused(client: httpx.AsyncClient):
    response = await client.post("/api/tasks", headers=ADMIN, json={
        "from_agent": "mausbot", "to_agent": "duet", "title": "t", "instructions": "i",
        "app": "unknown"})
    assert response.status_code == 422


def test_shared_code_names_no_app():
    """Only these files may know OpenBot by its ID. The rest must use the registry."""
    allowed = {"core/apps.py", "acp/openbot.py", "main.py", "ui/setup_guide.py"}
    root = Path(agentRelay.__file__).parent
    found = {
        path.relative_to(root).as_posix()
        for path in root.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Constant) and node.value == "openbot"
    }
    assert found <= allowed
