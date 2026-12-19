"""Rotate a valid Muse session without starting a browser or sending a chat."""
import json
import os
import stat
import subprocess
import sys
import tempfile
from http.cookies import SimpleCookie
from pathlib import Path

import httpx


def merge(header, changes):
    # A successful auth/check may leave a fresh login untouched. renew()
    # still checks that the existing cookie opens the configured VM.
    if changes == []:
        return header
    parts = [part.strip().partition("=") for part in header.split(";")]
    updated = {}
    for line in changes:
        parsed = SimpleCookie()
        parsed.load(line)
        if len(parsed) != 1:
            raise ValueError()
        name, item = next(iter(parsed.items()))
        if name not in ("hatch_sess", "hatch_gw"):
            raise ValueError()
        if not item.value and item["max-age"] == "0":
            updated.pop(name, None)
            continue
        if (not item["secure"] or not item["httponly"] or item["path"] != "/"
                or item["domain"].lstrip(".").lower() != "muse.ai"
                or int(item["max-age"]) < 86400 or not item.value
                or not item.value.isascii() or not item.value.isprintable()
                or ";" in item.value):
            raise ValueError()
        updated[name] = item.value
    if "hatch_sess" not in updated:
        raise ValueError()
    kept = []
    for name, sep, value in parts:
        if not sep or not name:
            raise ValueError()
        if name not in updated:
            kept.append(name + "=" + value)
    return "; ".join(kept + [k + "=" + v for k, v in updated.items()])


def verify(vm, header):
    response = httpx.get("https://muse.ai/", headers={"Cookie": header}, timeout=12,
                         follow_redirects=False, trust_env=False)
    response.raise_for_status()
    init = response.text.rsplit("__HATCH_GATEWAY_INIT__=", 1)
    if len(init) != 2 or json.JSONDecoder().raw_decode(init[1])[0].get("vmName") != vm:
        raise ValueError()


def request_changes(header):
    result = subprocess.run([
        "systemd-run", "--quiet", "--pipe", "--wait", "--collect",
        "-p", "DynamicUser=yes", "-p", "PrivateTmp=yes", "-p", "ProtectHome=yes",
        "-p", "NoNewPrivileges=yes", "-p", "MemoryMax=128M", "-p", "RuntimeMaxSec=35",
        "-p", "LimitCORE=0", "/usr/bin/node", str(Path(__file__).with_name("refresh.cjs")),
    ], input=json.dumps({"cookie": header}).encode(), stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, check=True, timeout=40)
    return json.loads(result.stdout)


def renew(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.geteuid():
        raise PermissionError()
    original = path.read_bytes()
    lines = original.decode("utf-8-sig").splitlines()
    values = {}
    for i, line in enumerate(lines):
        key, sep, value = line.partition("=")
        key = key.strip().lower()
        if sep and key in ("vm_id", "cookie"):
            if key in values or not value.strip():
                raise ValueError()
            values[key] = value.strip()
            if key == "cookie":
                index = i
    vm, old = values["vm_id"], values["cookie"]
    new = merge(old, request_changes(old))
    verify(vm, new)
    if new == old:
        return False
    lines[index] = "cookie=" + new
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        tmp = Path(temp.name)
        try:
            temp.write(("\n".join(lines) + "\n").encode())
            temp.flush()
            os.fsync(temp.fileno())
            current = path.lstat()
            if (not os.path.samestat(info, current) or current.st_ctime_ns != info.st_ctime_ns
                    or path.read_bytes() != original):
                raise RuntimeError()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    return True


if __name__ == "__main__":
    try:
        import fcntl
        target = Path(sys.argv[1])
        with target.open("rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            changed = renew(target)
        print("Muse session verified", "updated" if changed else "unchanged")
    except Exception as exc:
        print("Muse refresh failed, check login or connectivity", type(exc).__name__)
        sys.exit(1)
