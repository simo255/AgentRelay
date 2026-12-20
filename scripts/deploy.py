"""Install one commit on the server and on every gateway, and prove that it is what runs.

    python scripts/deploy.py --check     compare the installed files with HEAD, change nothing
    python scripts/deploy.py             install HEAD
    python scripts/deploy.py --ref REF   install another commit, for example to go back

Settings are in deploy.toml. See deploy.example.toml. Needs Python 3.12, git and pip here, and ssh
for a remote host.
"""

import argparse
import hashlib
import io
import json
import re
import shlex
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Runs with the Python of a target. It only uses the standard library.
AGENT = r'''
import hashlib, importlib.metadata, importlib.util, json, pathlib, shutil, sys, tarfile, time
import urllib.request
op, *args = json.loads(REQUEST)
def site():
    spec = importlib.util.find_spec("agentRelay")
    return pathlib.Path(spec.origin).parent.parent if spec else None
def parts(root):
    return [root / "agentRelay", *root.glob("agent[Rr]elay-*.dist-info")]
def inspect():
    root = site()
    if root is None:
        return {"version": None, "files": {}}
    files = {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in (root / "agentRelay").rglob("*")
             if p.is_file() and "__pycache__" not in p.parts}
    return {"version": importlib.metadata.version("agentRelay"), "files": files}
def backup():
    root = site()
    if root is None:
        return None
    folder = pathlib.Path(sys.prefix).parent / "deploy-backups"
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / time.strftime("agentRelay-%Y%m%d-%H%M%S.tar.gz", time.gmtime())
    with tarfile.open(path, "w:gz") as tar:
        for part in parts(root):
            tar.add(part, part.name)
    return [str(path), str(root)]
def restore(path, root):
    root = pathlib.Path(root)
    for part in parts(root):
        shutil.rmtree(part, ignore_errors=True)
    with tarfile.open(path) as tar:
        tar.extractall(root, filter="data")
def health(url, version):
    seen = None
    for _ in range(60):
        try:
            with urllib.request.urlopen(url, timeout=3) as answer:
                seen = json.load(answer).get("version", "unknown")
            if version is None or seen == version:
                return None
        except (OSError, ValueError) as exc:
            seen = type(exc).__name__
        time.sleep(0.5)
    return f"expected version {version}, got {seen}"
print(json.dumps(globals()[op](*args)))
'''


class DeployError(Exception):
    pass


def run(command: list[str], **options) -> subprocess.CompletedProcess:
    done = subprocess.run(command, capture_output=True, **options)
    if done.returncode:
        error = done.stderr.decode(errors="replace").strip() or f"exit code {done.returncode}"
        raise DeployError(f"{command[0]}: {error[-1500:]}")
    return done


def git(*args: str) -> bytes:
    return run(["git", "-C", str(ROOT), *args]).stdout


@dataclass
class Target:
    name: str
    python: str
    install: str
    container: str = ""
    restart: str = ""
    health: str = ""


@dataclass
class Host:
    """The machine with every target. Without an address, this one."""

    address: str = ""
    key: str = ""

    def shell(self, command: str, data: bytes = b"") -> bytes:
        if not self.address:
            return run(["bash", "-c", command], input=data).stdout
        key = ["-i", str(Path(self.key).expanduser())] if self.key else []
        return run(["ssh", "-o", "BatchMode=yes", *key, self.address, command], input=data).stdout

    def inside(self, target: Target, command: str, data: bytes = b"") -> bytes:
        if target.container:
            command = f"docker exec -i {shlex.quote(target.container)} sh -c {shlex.quote(command)}"
        return self.shell(command, data)

    def agent(self, target: Target, op: str, *args):
        # Sent as a line of the script: no shell between here and there can change it.
        script = f"REQUEST = {json.dumps(json.dumps([op, *args]))}\n{AGENT}"
        command = f"{shlex.quote(target.python)} -I -"
        return json.loads(self.inside(target, command, script.encode()))


def build(ref: str, folder: Path) -> tuple[Path, str]:
    """Build a wheel from a commit, never from the working folder."""
    commit = git("rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()[:12]
    source = folder / "source"
    with tarfile.open(fileobj=io.BytesIO(git("archive", "--format=tar", commit))) as tar:
        tar.extractall(source, filter="data")
    project = source / "pyproject.toml"
    text, count = re.subn(
        r'(?m)^version = "([^"+]+)"', rf'version = "\g<1>+g{commit}"',
        project.read_text(encoding="utf-8"), count=1)
    if not count:
        raise DeployError("No version in pyproject.toml")
    project.write_text(text, encoding="utf-8")
    run([sys.executable, "-m", "pip", "wheel", "-q", "--no-deps", "-w", str(folder), str(source)])
    (wheel,) = folder.glob("*.whl")
    return wheel, tomllib.loads(text)["project"]["version"]


def contents(wheel: Path) -> dict[str, str]:
    with zipfile.ZipFile(wheel) as archive:
        return {name: hashlib.sha256(archive.read(name)).hexdigest()
                for name in archive.namelist() if name.startswith("agentRelay/")}


def differences(wanted: dict[str, str], found: dict[str, str]) -> list[str]:
    return [
        f"{'missing' if name not in found else 'extra' if name not in wanted else 'different'}: "
        f"{name}"
        for name in sorted(wanted.keys() | found.keys()) if wanted.get(name) != found.get(name)
    ]


def check(host: Host, targets: list[Target], wheel: Path, version: str) -> bool:
    same = True
    for target in targets:
        found = host.agent(target, "inspect")
        changes = differences(contents(wheel), found["files"])
        same = same and not changes
        result = f"{len(changes)} files differ from" if changes else "same files as"
        print(f"{target.name}: installed {found['version']}, {result} {version}")
        for line in changes:
            print(f"  {line}")
    return same


def install(host: Host, target: Target, wheel: Path, version: str) -> None:
    saved = host.agent(target, "backup")
    print(f"{target.name}: backup {saved[0] if saved else 'not needed'}")
    folder = host.inside(target, "mktemp -d").decode().strip()
    remote = f"{folder}/{wheel.name}"
    try:
        try:
            host.inside(target, f"cat > {shlex.quote(remote)}", wheel.read_bytes())
            host.inside(target, target.install.replace("{wheel}", shlex.quote(remote)))
            changes = differences(contents(wheel), host.agent(target, "inspect")["files"])
            if changes:
                raise DeployError("installed files are wrong: " + ", ".join(changes[:5]))
            if target.restart:
                host.shell(target.restart)
            if target.health and (problem := host.agent(target, "health", target.health, version)):
                raise DeployError(problem)
        except DeployError as exc:
            if not saved:
                raise
            host.agent(target, "restore", *saved)
            if target.restart:
                host.shell(target.restart)
            back = target.health and host.agent(target, "health", target.health, None)
            raise DeployError(f"{exc}\nThe previous version was put back"
                              + (f", but it does not answer: {back}" if back else ".")) from None
    finally:
        host.inside(target, f"rm -rf {shlex.quote(folder)}")
    print(f"{target.name}: installed {version}"
          + ("" if target.restart else ". Running gateways keep the old version until restarted"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ref", default="HEAD", help="commit to install (default: HEAD)")
    parser.add_argument("--check", action="store_true", help="compare only, change nothing")
    parser.add_argument("--config", type=Path, default=ROOT / "deploy.toml")
    args = parser.parse_args(argv)
    try:
        if not args.config.is_file():
            raise DeployError(f"{args.config} not found. Copy deploy.example.toml first.")
        config = tomllib.loads(args.config.read_text(encoding="utf-8"))
        targets = [Target(**item) for item in config.pop("target")]
        host = Host(**config)
        if not args.check and args.ref == "HEAD" and git("status", "--porcelain").strip():
            raise DeployError("Some changes are not committed. Commit them first: "
                              "only a commit can be installed again later.")
        with tempfile.TemporaryDirectory() as folder:
            wheel, version = build(args.ref, Path(folder))
            if args.check:
                return 0 if check(host, targets, wheel, version) else 1
            for target in targets:
                install(host, target, wheel, version)
        return 0
    except DeployError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
