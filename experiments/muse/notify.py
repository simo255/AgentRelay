"""One-shot renewal status handler. Only incident metadata goes to disk."""
import asyncio
import json
import os
import sys
from pathlib import Path

DOWN = ("🔴 Muse — Trois tentatives de renouvellement ont échoué. "
        "Vérifie ta connexion sur muse.ai. Si elle a expiré, reconnecte-toi et "
        "actualise le fichier de session sur le VPS. Ne partage aucun cookie dans le chat.")
UP = ("🟢 Muse — La session est de nouveau valide. "
      "AgentRelay a vérifié la connexion à la même machine Muse. Aucune action requise.")


def stamp(path):
    try:
        return path.stat().st_mtime_ns
    except FileNotFoundError:
        return 0


def store(path, state):
    if not state["failures"] and not state["pending"]:
        path.unlink(missing_ok=True)
        return
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.replace(tmp, path)


async def handle(path, outcome, session, send, test=False):
    state = (json.loads(path.read_text()) if path.exists()
             else {"failures": 0, "pending": [], "file": 0})
    if outcome == "failure":
        state["failures"] += 1
        state["file"] = stamp(session)
        if state["failures"] == 3:
            state["pending"].append("down")
    elif outcome == "success":
        if state["failures"] >= 3:
            state["pending"].append("up")
        state["failures"] = 0
    elif outcome != "retry":
        raise ValueError()
    store(path, state)
    prefix = ("[TEST AgentRelay — simulation isolée, ta vraie session reste valide. "
              "Indique clairement TEST et précise de ne rien faire.] " if test else "")
    while state["pending"]:
        event = state["pending"][0]
        text = DOWN if event == "down" else UP
        if test and event == "down":
            text = "🔴 Muse — Échec simulé après trois tentatives. Aucune action nécessaire."
        if not await send(prefix + text):
            print("OpenBot unavailable, delivery pending")
            return
        state["pending"].pop(0)
        store(path, state)
        print("OpenBot accepted", event)


def main():
    import fcntl

    from dotenv import dotenv_values

    from agentRelay.bridges.openbot_alerts import OpenBotAlerts

    env = dotenv_values("/opt/agent-relay/.env", interpolate=False)
    session = Path(env["MUSE_SESSION_PATH"])
    test = "--test" in sys.argv
    path = session.parent / ("muse-alert-test.json" if test else "muse-alert.json")
    sender = OpenBotAlerts(env["OPENBOT_WEBHOOK_URL"], env["OPENBOT_WEBHOOK_SECRET"], 8)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if "--retry" in sys.argv:
            outcome = "retry"
            if path.exists():
                state = json.loads(path.read_text())
                if state["failures"] and stamp(session) and stamp(session) != state["file"]:
                    from renew import verify

                    from agentRelay.bridges.muse_bridge import MuseBridge
                    try:
                        verify(*MuseBridge(str(session))._session())
                        outcome = "success"
                    except Exception:
                        print("Replacement session not yet verified")
        else:
            outcome = "success" if os.environ["SERVICE_RESULT"] == "success" else "failure"
        asyncio.run(handle(path, outcome, session, sender.send_alert, test))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("Muse alert handler failed", type(exc).__name__)
        sys.exit(1)
