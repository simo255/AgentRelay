"""Run on a relay host for one bounded remote-computer transport experiment."""
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

from agentRelay.config import Settings
from agentRelay.files import FileStore


def report(*args):
    print(datetime.now(timezone.utc).isoformat(), *args, flush=True)


def run(base):
    cfg = Settings()
    files = FileStore(cfg.files_path, base)
    url = files.save("signal.txt", b"WAIT")
    directory = files.root / url.split("/")[-2]
    signal = directory / "signal.txt"
    staging = directory / "next.txt"
    receipt = None
    task = None
    with httpx.Client(base_url="http://127.0.0.1:8200/api/",
                      headers={"Authorization": "Bearer " + cfg.hub_api_token},
                      trust_env=False) as api:
        try:
            # Force an old atime so the first GET is observable on relatime filesystems.
            import os
            os.utime(signal, (1, time.time()))
            report(url)
            deadline = time.monotonic() + 300
            while signal.stat().st_atime < 2:
                if time.monotonic() > deadline:
                    report("No reader")
                    return
                time.sleep(0.25)
            report("First read")
            time.sleep(45)
            code = secrets.token_hex(5)
            receipt = directory / (code[::-1] + ".txt")
            receipt.write_text("ACK")
            os.utime(receipt, (1, time.time()))
            data = dict(from_agent="mausbot", to_agent="gemini", title="Temporary transport probe",
                        instructions="Reverse these characters: " + code,
                        notify_origin=False, wake_target=True)
            task = api.post("tasks", json=data).raise_for_status().json()["task"]["id"]
            staging.write_text(code)
            staging.replace(signal)
            report("Signal released", task, code)
            start = time.monotonic()
            while receipt.stat().st_atime < 2 and time.monotonic() - start < 100:
                time.sleep(0.2)
            report("Signal read", signal.stat().st_atime > 2,
                   "Receipt read", receipt.stat().st_atime > 2,
                   "Elapsed", round(time.monotonic() - start, 2))
        finally:
            for item in (signal, staging, receipt):
                if item is not None:
                    item.unlink(missing_ok=True)
            directory.rmdir()
            if task:
                api.post(f"tasks/{task}/cancel").raise_for_status()
                report("Test task closed")


if __name__ == "__main__":
    import sys
    run(sys.argv[1])
