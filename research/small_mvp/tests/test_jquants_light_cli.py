import fcntl
import json
import os
import subprocess
from unittest.mock import Mock

import pytest

from research.small_mvp import jquants_light_cli as cli
from .test_jquants_light_activation import NOW, fake_client, files, light, save, setup


def output(index=-1, fault=""):
    blocks = []
    for i, unit in enumerate(cli.UNITS):
        state = "disabled" if unit.endswith(".timer") else "static"
        fields = dict(zip(cli.FIELDS, (unit, "loaded", "inactive", "dead", state)))
        if i == index:
            key, value = fault.split("=")
            fields[key] = value
        blocks.append("\n".join(f"{k}={v}" for k, v in fields.items()))
    return ("\n\n".join(blocks) + "\n").encode()


def reply(data):
    return subprocess.CompletedProcess([], 0, data, b"")


@pytest.fixture(autouse=True)
def stub(monkeypatch):
    show = Mock(return_value=reply(output()))
    monkeypatch.setattr(cli, "show_units", show)
    monkeypatch.setattr(cli, "clock", lambda: NOW)
    return show


@pytest.mark.parametrize("index", range(4))
@pytest.mark.parametrize("fault", ["Id=unknown", "LoadState=not-found", "ActiveState=failed",
                                   "ActiveState=activating", "SubState=running", "UnitFileState=masked",
                                   "UnitFileState=enabled", "UnitFileState=unknown", "Extra=bad"])
def test_closed(index, fault, stub, capsys):
    stub.return_value = reply(output(index, fault))
    assert cli.main(["check"]) == 2
    assert capsys.readouterr().out == "BLOCKED\n"


def test_check(stub, monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(light, "run", Mock(side_effect=AssertionError))
    assert cli.main(["check"]) == 0
    assert capsys.readouterr().out == "READY_FOR_ADMIN_REVIEW\n"
    args, kw = stub.call_args
    assert args[0] == ["/usr/bin/systemctl", "--user", "show",
                       "--property=Id,LoadState,ActiveState,SubState,UnitFileState", *cli.UNITS]
    assert kw["timeout"] == 5 and kw["env"]["LC_ALL"] == "C"
    for data in (b"", output(0, "UnitFileState=static"), output(1, "Id="+cli.UNITS[3])):
        stub.return_value = reply(data)
        assert cli.main(["check"]) == 2
    capsys.readouterr()
    stub.side_effect = subprocess.TimeoutExpired("secret", 5)
    assert cli.main(["check"]) == 1
    assert capsys.readouterr().out == "ERROR\n"
    light.run.assert_not_called()
    assert not list(tmp_path.iterdir())


def test_active(stub, setup, monkeypatch, capsys):
    home, _, _ = setup
    stub.return_value = reply(output(3, "ActiveState=active"))
    monkeypatch.setattr(light, "read", Mock(side_effect=AssertionError))
    monkeypatch.setattr(light, "daily_connection", Mock(side_effect=AssertionError))
    assert cli.main(["acquire", str(home), "/fake/in", "/fake/out"]) == 2
    assert capsys.readouterr().out == "BLOCKED\n"
    light.read.assert_not_called()
    light.daily_connection.assert_not_called()


@pytest.fixture
def pilot(setup, tmp_path, capsys):
    home, old, cfg = setup
    vault = tmp_path/"vault"
    vault.mkdir(mode=0o700)
    before = files(old), files(home)
    assert cli.main(["plan", str(home)]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["through"] == "2021-02-09" and plan["windows"]
    assert (files(old), files(home)) == before and not os.listxattr(home)
    seal = vault/"seal"
    seal.write_text(plan["seal"])
    seal.chmod(0o600)
    return home, seal, vault/"first"


def invoke(action, *paths):
    return cli.main([action, *map(str, paths)])


def test_pilot(pilot, setup, monkeypatch, capsys, stub):
    home, seal, first = pilot
    _, old, cfg = setup
    before = files(old)
    calls = []
    client = Mock(return_value=fake_client(cfg, calls))
    monkeypatch.setenv("JQUANTS_API_KEY", "synthetic-secret")
    monkeypatch.setattr(light, "daily_connection", client)
    runner = Mock(wraps=light.run)
    monkeypatch.setattr(light, "run", runner)
    second, third = seal.parent/"second", seal.parent/"third"
    assert invoke("init", home, seal, first) == 0
    snapshot = files(seal.parent), files(home)
    assert invoke("plan", home, first) == 0
    assert snapshot == (files(seal.parent), files(home))
    client.assert_not_called()
    assert invoke("acquire", home, first, second) == 0
    assert invoke("learn", home, second, third) == 0
    assert [call.kwargs["connect"] for call in runner.call_args_list] == [None, None, client, None]
    assert len(calls) == 3 and client.call_count == 1 and stub.call_count > 15
    assert json.loads(third.read_bytes())["status"] == "COMPLETED"
    for path in (first, second, third):
        assert path.stat().st_mode & 0o777 == 0o600
        assert b"synthetic-secret" not in path.read_bytes()
    assert "synthetic-secret" not in capsys.readouterr().out
    assert files(old) == before


@pytest.mark.parametrize("fault", ["mode", "dir", "link", "hard", "collision", "locked",
                                   "free", "light", "same", "relative", "other", "bad"])
def test_before_init(pilot, setup, fault):
    home, seal, target = pilot
    fd = os.open(seal.parent, os.O_DIRECTORY)
    try:
        if fault == "mode":
            seal.chmod(0o644)
        elif fault == "dir":
            seal.parent.chmod(0o755)
        elif fault == "link":
            seal.rename(seal.parent/"real")
            seal.symlink_to("real")
        elif fault == "hard":
            os.link(seal, seal.parent/"other")
        elif fault == "collision":
            target.write_text("keep")
        elif fault == "locked":
            fcntl.flock(fd, fcntl.LOCK_EX)
        elif fault in ("free", "light"):
            folder = setup[1] if fault == "free" else home/"dataset"
            seal = seal.rename(folder/"seal")
            target = folder/"out"
        elif fault == "same":
            target = seal
        elif fault == "relative":
            target = "out"
        elif fault == "other":
            target = home.parent/"out"
        else:
            seal.write_text("bad")
        before = files(seal.parent)
        assert invoke("init", home, seal, target) != 0
        assert not os.listxattr(home) and files(seal.parent) == before
    finally:
        os.close(fd)


def test_failure(pilot, monkeypatch, capsys):
    home, seal, target = pilot
    def fail(*args):
        print("secret")
        raise RuntimeError("secret")
    monkeypatch.setattr(cli.Ledger, "publish", fail)
    assert invoke("init", home, seal, target) == 1
    assert capsys.readouterr().out == "ERROR\n"
    assert light.ANCHOR in os.listxattr(home)
    assert (seal.parent/cli.PENDING).exists() and not target.exists()
    before = files(seal.parent)
    assert invoke("learn", home, seal, seal.parent/"retry") != 0
    assert files(seal.parent) == before


def test_gate_change(pilot, stub):
    stub.side_effect = [reply(output()), reply(output(1, "ActiveState=active"))]
    assert invoke("init", *pilot) == 2
    assert not os.listxattr(pilot[0])


def test_collision_during_publish(pilot, monkeypatch):
    home, seal, target = pilot
    create = cli.create

    def race(fd, name, data):
        st = create(fd, name, data)
        if b"INITIALIZED" in data:
            target.write_bytes(b"keep")
        return st

    monkeypatch.setattr(cli, "create", race)
    assert invoke("init", *pilot) != 0
    assert target.read_bytes() == b"keep"
    assert (seal.parent/cli.PENDING).exists()
    assert (seal.parent/cli.TEMP).exists()


def test_contract_before_free(setup, monkeypatch):
    home, old, cfg = setup
    cfg["contract"]["confirmed"] = False
    save(home, cfg)
    opener = Mock(wraps=light._open)
    monkeypatch.setattr(light, "_open", opener)
    assert invoke("plan", home) != 0
    assert all(call.args[1] != old for call in opener.call_args_list)


def test_missing_key(pilot, monkeypatch):
    home, seal, target = pilot
    monkeypatch.delenv("JQUANTS_API_KEY", raising=False)
    assert invoke("init", *pilot) == 0
    assert invoke("acquire", home, target, seal.parent/"next") != 0
    light.bridge.auto.load_env.assert_not_called()
