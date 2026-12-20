"""Compatibility wrapper around the relay Gemini Agent transport."""

from agentRelay.bridges.gemini_transport import (  # noqa: F401
    AGENT,
    ENDPOINT,
    ORIGIN,
    Candidate,
    Rejected,
    Session,
    frames,
    parse,
    payload,
    preflight,
    send,
)

import argparse
import importlib
import json
import secrets
import sys
from pathlib import Path

import httpx


def probe(client, session):
    marker = "AR-" + secrets.token_hex(8)
    result = send(
        client, session, f"Reply exactly {marker} without using tools or taking other actions."
    )
    if result.text != marker:
        raise Rejected("unexpected challenge reply")
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", help="Trusted local module exposing open_session()")
    args = parser.parse_args()
    try:
        if not args.provider:
            with httpx.Client(trust_env=False) as client:
                preflight(client)
            raise Rejected("Agent route reachable. No sign-in provider configured. No POST sent.")
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        with importlib.import_module(args.provider).open_session() as (client, session):
            result = probe(client, session)
            print(
                json.dumps(
                    {
                        "status": "needs_agent_thread_check",
                        "marker": result.text,
                        "elapsed_seconds": round(result.elapsed, 3),
                    }
                )
            )
    except Rejected as exc:
        raise SystemExit(str(exc)) from None
    except httpx.HTTPError:
        raise SystemExit("network error") from None
    except Exception:
        raise SystemExit("provider or transport error") from None


if __name__ == "__main__":
    main()
