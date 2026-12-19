import importlib.util
import os
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "renew", Path(__file__).parents[1] / "integrations/muse/renew.py"
)
renew = importlib.util.module_from_spec(spec)
spec.loader.exec_module(renew)

ATTR = "; Max-Age=2592000; Secure; HttpOnly; Path=/; Domain=.muse.ai"
VALID = "hatch_sess=new" + ATTR


def test_rotate():
    result = renew.merge("hatch_sess=old; other=a=b; hatch_gw=older", [
        "hatch_sess=; Max-Age=0; Path=/", VALID, "hatch_gw=fresh" + ATTR,
    ])
    assert result == "other=a=b; hatch_sess=new; hatch_gw=fresh"


def test_no_rotation_still_verifies_vm(tmp_path, monkeypatch):
    path = tmp_path / "session"
    path.write_text("vm_id=test\ncookie=hatch_sess=old\n")
    path.chmod(0o600)
    if os.name != "posix":
        pytest.skip("Linux file permissions")
    monkeypatch.setattr(renew, "request_changes", lambda _: [])
    checks = []
    monkeypatch.setattr(renew, "verify", lambda vm, header: checks.append((vm, header)))
    assert not renew.renew(path)
    assert checks == [("test", "hatch_sess=old")]


@pytest.mark.parametrize("change", [
    "hatch_sess=; Max-Age=0", "other=bad" + ATTR, VALID.replace(".muse.ai", ".example.org"),
    VALID.replace("Secure", ""), VALID.replace("2592000", "0"), VALID.replace("Path=/", "Path=/a"),
])
def test_invalid_cookie(change):
    with pytest.raises(ValueError):
        renew.merge("hatch_sess=old", [change])


@pytest.mark.skipif(os.name != "posix", reason="Linux permissions and atomic file swap")
@pytest.mark.parametrize("case", ["changed", "mismatch", "concurrent", "error"])
def test_swap(tmp_path, monkeypatch, case):
    path = tmp_path / "session"
    original = "vm_id=test\ncookie=hatch_sess=old\n"
    path.write_text(original)
    path.chmod(0o600)

    def verify(vm, header):
        assert vm == "test" and header == "hatch_sess=new"
        if case == "mismatch":
            raise ValueError()
        if case == "concurrent":
            path.write_text("manual")
        if case == "error":
            raise TimeoutError()

    monkeypatch.setattr(renew, "request_changes", lambda _: [VALID])
    monkeypatch.setattr(renew, "verify", verify)
    if case == "changed":
        assert renew.renew(path)
        assert path.read_text() == original.replace("old", "new")
    else:
        with pytest.raises((ValueError, RuntimeError, TimeoutError)):
            renew.renew(path)
        assert path.read_text() == ("manual" if case == "concurrent" else original)
    assert path.stat().st_mode & 0o777 == 0o600
    assert list(tmp_path.iterdir()) == [path]
