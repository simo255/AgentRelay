"""Linux-only isolated ACP -> HTTP MCP -> Unix socket -> mock stdio MCP smoke test."""

import asyncio
import json
import sys
import tempfile
from pathlib import Path


async def smoke(agent):
    import httpx

    from agentRelay.acp import native
    from agentRelay.acp.gateway import ACPGateway
    from agentRelay.config import Settings
    from agentRelay.main import create_app

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        native.ROOT = root
        (root / "data").mkdir()
        (root / "data/bots.json").write_text('[{"id":"test-id","name":"Peer"}]')
        sock = str(root / "run/roster.sock")
        cfg = Settings(
            _env_file=None,
            hub_api_token="test",
            agent_api_tokens=f"{agent}=test-agent",
            database_url=f"sqlite+aiosqlite:///{tmp}/test.db",
            mcp_subscriptions_path=str(root / "subs.json"),
            oauth_state_path=str(root / "oauth.json"),
            dots_mcp_events_enabled=False,
            dots_bot_id="ivy" if agent == "dots" else "",
            muse_bot_id="ivy" if agent == "muse" else "",
            relay_socket=sock,
        )
        app = create_app(cfg)
        sent = []

        async def record(x):
            sent.append(x)

        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as client,
        ):
            headers = {
                "Authorization": "Bearer test-agent",
                "Accept": "application/json, text/event-stream",
            }
            init = await client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 0,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "phase1", "version": "1"},
                    },
                },
            )
            headers.update({k: v for k, v in init.headers.items() if k == "mcp-session-id"})
            await client.post(
                "/mcp",
                headers=headers,
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            )

            async def tool(name, **args):
                resp = await client.post(
                    "/mcp",
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "method": "tools/call",
                        "id": 1,
                        "params": {"name": name, "arguments": args},
                    },
                )
                assert resp.status_code == 200, resp.text
                result = resp.json()["result"]
                assert not result.get("isError"), result
                return result["structuredContent"]

            gw = ACPGateway(
                "http://testserver",
                "test",
                agent,
                timeout_sec=15,
                bot_id="ivy",
                socket_path=sock,
                write_line=record,
            )
            session = gw.store.create(agent)
            sid = session.session_id
            proxy = root / "proxy.py"
            proxy.write_text("""from mcp.server.mcpserver import MCPServer
m=MCPServer(name='fixture')
@m.tool()
def list_bots() -> str:
    return 'Bots you can reach:\\n- Peer [id: test-id, model: dummy]'
@m.tool()
def coordinate_bots(bot_ids: list[str], message: str) -> str:
    import json
    return json.dumps({'receipts': [{'botId': bot_ids[0], 'botName': 'Peer',
        'outcome': 'queued', 'detail': 'ok', 'requestId': 'as_1'}]})
@m.tool()
def assignment_status(id: str = '') -> str:
    return 'done'
m.run()
""")
            gw.native[sid] = native.Native(
                "ivy",
                "thread",
                True,
                sys.executable,
                str(proxy),
                {"OMB_COMMS_TOKEN": "not-a-real-token"},
                socket=sock,
            )
            await gw.handle_message(
                {
                    "method": "session/prompt",
                    "id": 2,
                    "params": {"sessionId": sid, "prompt": "hello"},
                },
                client,
            )
            for _ in range(100):
                if session.active_task_id and any(
                    x.get("method") == "session/update" for x in sent
                ):
                    break
                await asyncio.sleep(0.02)
            items = await tool("task_list", agent_id=agent)
            if isinstance(items, dict):
                items = items["result"]
            turn = items[0]["mausbot"]["turn_id"]
            key = session.active_task_id
            args = dict(task_id=key, turn_id=turn)
            assert items[0]["task"]["instructions"].startswith("[Group ")
            assert (await tool("group_history", **args))["messages"] == []
            bots = await tool("mausbot_list_bots", **args)
            assert bots["scope"] == "group"
            assert bots["bots"] == [{"id": "test-id", "name": "Peer"}]
            assert bots["task_id"] == key and "task_submit" in bots["next_action"]
            assert bots == await tool("mausbot_list_bots", **args)
            ask = dict(args, bot_ids=["test-id"], message="Check it")
            receipt = await tool("mausbot_coordinate", **ask)
            assert receipt["receipts"][0]["assignment_id"] == "as_1"
            assert receipt == await tool("mausbot_coordinate", **ask)
            await tool("task_submit", task_id=key, agent_id=agent, result="ok")
            await asyncio.gather(*gw._inflight_prompts.values())
            assert sent[-1]["result"]["stopReason"] == "end_turn"

            # OpenMausBot resumes Dots with the colleague's report as an ordinary prompt.
            report = "[From @Peer (bot) · report on assignment as_1: done · information only]\nOK"
            clock = "Current time when this message was sent: Monday, 2026-12-14 10:00 UTC.\n\n"
            prompt = "You are Dots, an OpenMausBot bot.\n\n" + clock + report
            await gw.handle_message(
                {
                    "method": "session/prompt",
                    "id": 3,
                    "params": {"sessionId": sid, "prompt": prompt},
                },
                client,
            )
            for _ in range(100):
                if session.active_task_id not in (None, key):
                    break
                await asyncio.sleep(0.02)
            for _ in range(100):
                resumed = await tool("task_list", agent_id=agent)
                resumed = resumed["result"] if isinstance(resumed, dict) else resumed
                if "mausbot" in resumed[0]:
                    break
                await asyncio.sleep(0.02)
            assert len(resumed) == 1 and resumed[0]["task"]["instructions"].endswith(report)
            assert resumed[0]["mausbot"]["turn_id"] != turn
            history = await tool(
                "group_history", task_id=session.active_task_id,
                turn_id=resumed[0]["mausbot"]["turn_id"],
            )
            assert [m["text"] for m in history["messages"]] == [
                items[0]["task"]["instructions"], "ok",
            ]
            await tool(
                "task_submit", task_id=resumed[0]["task"]["id"], agent_id=agent, result="final"
            )
            await asyncio.gather(*gw._inflight_prompts.values())
            assert sent[-1] == {"jsonrpc": "2.0", "id": 3, "result": {"stopReason": "end_turn"}}
            assert "final" in json.dumps(sent[-2])
            assert "not-a-real-token" not in json.dumps([items, bots, sent])
            assert b"not-a-real-token" not in (root / "test.db").read_bytes()
            print(f"PASS {agent}:",
                  "HTTP MCP, Linux socket, mock native MCP, replay, delegation and resume")


if __name__ == "__main__":
    for name in ("dots", "muse"):
        asyncio.run(smoke(name))
