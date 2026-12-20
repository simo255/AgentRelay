"""A failed installation puts the previous version back."""

import importlib.util
import zipfile
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "deploy", Path(__file__).parent.parent / "scripts" / "deploy.py")
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)


class FakeHost:
    def __init__(self, files, health):
        self.files, self.health, self.calls = files, health, []

    def shell(self, command, data=b""):
        self.calls.append(command)
        return b""

    def inside(self, target, command, data=b""):
        return b"/tmp/x\n"

    def agent(self, target, op, *args):
        self.calls.append(op)
        return {"backup": ["/b.tar.gz", "/site"], "inspect": {"version": "v", "files": self.files},
                "health": self.health if args[-1:] != (None,) else None, "restore": None}[op]


@pytest.fixture
def wheel(tmp_path):
    path = tmp_path / "agentrelay.whl"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("agentRelay/main.py", "new")
        archive.writestr("agentrelay-1.dist-info/METADATA", "")
    return path


TARGET = deploy.Target("server", "python", "pip install {wheel}", restart="RESTART", health="URL")


def test_good_release_is_kept(wheel):
    host = FakeHost(deploy.contents(wheel), None)
    deploy.install(host, TARGET, wheel, "1+g1")
    assert host.calls == ["backup", "inspect", "RESTART", "health"]


@pytest.mark.parametrize("files, health", [(None, "no answer"), ({"agentRelay/old.py": "x"}, None)])
def test_bad_release_is_replaced_by_the_previous_one(wheel, files, health):
    host = FakeHost(files or deploy.contents(wheel), health)
    with pytest.raises(deploy.DeployError, match="previous version was put back"):
        deploy.install(host, TARGET, wheel, "1+g1")
    assert host.calls[-3:] == ["restore", "RESTART", "health"]


def test_differences_name_every_kind_of_change():
    assert deploy.differences({"a": "1", "b": "1", "c": "1"}, {"a": "1", "b": "2", "d": "1"}) == [
        "different: b", "missing: c", "extra: d"]
