"""Run one synthetic test from the VPS installation directory."""

import json
import secrets
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import httpx
from dotenv import dotenv_values
from sqlalchemy.engine import make_url

from agentRelay.bridges.muse_bridge import MuseBridge

mode = sys.argv[1]
env = dotenv_values(".env")
expected = "MUSE-OK-" + secrets.token_hex(3)
prompt = "Test technique. Réponds uniquement avec " + expected + ". Aucune autre action."
root = Path("/sys/fs/cgroup/system.slice")
relay = root / "agent-relay.service"
other_units = set(root.glob("run-*.service"))
api = httpx.Client(
    base_url="http://127.0.0.1:8200/api/",
    timeout=15,
    headers={"Authorization": "Bearer " + env["HUB_API_TOKEN"]},
)


def sample(group):
    cpu = int((group / "cpu.stat").read_text().split()[1])
    ram = int((group / "memory.current").read_text())
    return cpu / 1e6, ram / 1048576


base, initial = sample(relay)
peak = initial
cpu = ram = 0
start = time.monotonic()
if mode == "direct":
    vm, cookie = MuseBridge(env["MUSE_SESSION_PATH"])._session()
    unit = "muse-bench-" + secrets.token_hex(4)
    child = subprocess.Popen(
        [
            "systemd-run",
            "--quiet",
            "--pipe",
            "--wait",
            "--collect",
            "--unit",
            unit,
            "-p",
            "DynamicUser=yes",
            "-p",
            "PrivateTmp=yes",
            "-p",
            "MemoryMax=192M",
            "-p",
            "RuntimeMaxSec=110",
            "-p",
            "ProtectHome=yes",
            "-p",
            "NoNewPrivileges=yes",
            "/usr/bin/time",
            "-f",
            "rss_KiB=%M user_s=%U sys_s=%S",
            "/usr/bin/node",
            str(Path(__file__).resolve().parent / "build/direct.cjs"),
        ],
        stdin=subprocess.PIPE,
    )
    request = dict(vm=vm, cookie=cookie, prompt=prompt, expected=expected)
    child.stdin.write(json.dumps(request).encode())
    child.stdin.close()
elif mode == "relay":
    url = make_url(env["DATABASE_URL"])
    if url.get_backend_name() != "sqlite" or not url.database:
        raise SystemExit("The relay benchmark requires a SQLite database.")
    db = sqlite3.connect(Path(url.database).resolve().as_uri() + "?mode=ro", uri=True)
    r = api.post(
        "tasks",
        json=dict(
            from_agent="mausbot",
            to_agent="muse",
            title="Test latence Muse",
            instructions=prompt + " Utilise task_submit.",
            notify_origin=False,
            wake_target=True,
        ),
    )
    r.raise_for_status()
    tid = r.json()["task"]["id"]
else:
    raise ValueError(mode)

group = None
while time.monotonic() - start < 125:
    if mode == "direct":
        group = root / (unit + ".service")
        if child.poll() is not None:
            print("exit", child.returncode)
            break
    else:
        status, result = db.execute("SELECT status,result FROM tasks WHERE id=?", (tid,)).fetchone()
        if status in ("completed", "failed"):
            print(status, "exact", result == expected)
            break
        if group is None:
            groups = set(root.glob("run-*.service")) | set(root.glob("muse-turn-*.service"))
            for candidate in groups - other_units:
                try:
                    if candidate.name.startswith("muse-turn-") or any(
                        b"muse_browser.py" in Path("/proc", pid, "cmdline").read_bytes()
                        for pid in (candidate / "cgroup.procs").read_text().split()
                    ):
                        group = candidate
                except OSError:
                    pass
    if group:
        try:
            c, m = sample(group)
            cpu, ram = max(cpu, c), max(ram, m)
        except OSError:
            pass
    peak = max(peak, sample(relay)[1])
    time.sleep(0.1)
else:
    print("timeout")
print(
    mode,
    "seconds",
    round(time.monotonic() - start, 2),
    "worker",
    group and group.name,
    "cpu_s",
    round(cpu, 3),
    "peak_MiB",
    round(ram, 1),
    "relay_cpu_s",
    round(sample(relay)[0] - base, 3),
    "relay_initial_peak_MiB",
    round(initial, 1),
    round(peak, 1),
)
