"""Every chat app, defined once. The user writes in an app; agents (core/agents.py) answer there.

To add one, add it here, then its adapter in acp/apps.py. See docs/add-an-app.md.
The gateway imports this module too, so it must stay free of heavy libraries.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class ChatApp:
    id: str
    name: str
    # Name the app gives in clientInfo when it starts the ACP gateway.
    client_name: str


# OpenMausBot is also an agent that can receive messages. Tasks from every app are stored with
# from_agent="mausbot", and Task.app holds the real app when it is another one.
HOME_APP = ChatApp("mausbot", "OpenMausBot", "openmausbot")
OTHER_APPS: dict[str, ChatApp] = {
    app.id: app
    for app in (
        ChatApp("openbot", "OpenBot", "openbot"),
    )
}
_BY_CLIENT = {app.client_name: app.id for app in OTHER_APPS.values()}


def app_from_client(client_info: object) -> str | None:
    """Return the app that started the gateway. None means OpenMausBot or an unknown client."""
    name = client_info.get("name") if isinstance(client_info, dict) else None
    return _BY_CLIENT.get(name) if isinstance(name, str) else None


def app_name(sender: str) -> str:
    """Return the name to show for the app a task comes from."""
    return OTHER_APPS.get(sender, HOME_APP).name
