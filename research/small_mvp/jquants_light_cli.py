"""Linux administrator CLI. Run with python -B -m research.small_mvp.jquants_light_cli."""
import ctypes
import fcntl
import json
import os
import re
import stat
import subprocess
from subprocess import run as show_units
import sys
from contextlib import ExitStack, redirect_stdout, redirect_stderr
from datetime import datetime
from pathlib import Path

UNITS = tuple(f"{base}.{kind}" for base in ("jquants-scheduled-backfill", "v10-private-history")
              for kind in ("timer", "service"))
FIELDS = ("Id", "LoadState", "ActiveState", "SubState", "UnitFileState")
PENDING = ".pending"
TEMP = ".receipt"
SHA = r"[0-9a-f]{64}"


class Blocked(Exception):
    pass


def ensure(ok):
    if not ok:
        raise Blocked


def system():
    env = {"LC_ALL": "C"}
    for key in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
        if key in os.environ:
            env[key] = os.environ[key]
    result = show_units(
        ["/usr/bin/systemctl", "--user", "show", "--property=" + ",".join(FIELDS), *UNITS],
        env=env, timeout=5, check=True, capture_output=True,
        stdin=subprocess.DEVNULL)
    ensure(result.returncode == 0 and not result.stderr)
    seen = {}
    for block in result.stdout.decode("ascii").removesuffix("\n").split("\n\n"):
        lines = block.split("\n")
        ensure(len(lines) == len(FIELDS))
        props = dict(line.split("=", 1) for line in lines)
        ensure(set(props) == set(FIELDS))
        unit = props["Id"]
        ensure(unit in UNITS and unit not in seen)
        seen[unit] = props
        allowed = ("disabled",) if unit.endswith(".timer") else ("disabled", "static")
        ensure(props["LoadState"] == "loaded" and props["ActiveState"] == "inactive"
               and props["SubState"] == "dead" and props["UnitFileState"] in allowed)
    ensure(set(seen) == set(UNITS))
    # Both pairs passed the same policy. Adapt to activation's single-pair interface.
    timer, service = seen[UNITS[0]], seen[UNITS[1]]
    return timer["UnitFileState"], timer["ActiveState"], service["ActiveState"]


def clock():
    from .private_history_loop import JST
    return datetime.now(JST)


def absolute(name):
    path = Path(name)
    ensure(path.anchor == "/" and str(path) == name and ".." not in path.parts)
    return path


def create(fd, name, data):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(os.open(name, flags, 0o600, dir_fd=fd), "wb") as stream:
        st = os.fstat(stream.fileno())
        ensure(st.st_mode == stat.S_IFREG | 0o600 and st.st_nlink == 1
               and st.st_uid == os.geteuid())
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.fsync(fd)
    return st


def install(fd, name, data):
    st = create(fd, TEMP, data)
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    ensure(rename(fd, TEMP.encode(), fd, os.fsencode(name), 1) == 0)  # RENAME_NOREPLACE
    os.fsync(fd)
    return st


class Ledger:
    def __init__(self, stack, source, target):
        self.stack = stack
        self.source = absolute(source)
        self.directory = self.source.parent
        self.target = absolute(target) if target else None
        if self.target:
            ensure(self.target.parent == self.directory and self.target != self.source
                   and self.target.name not in (TEMP, PENDING))
        self.pending = None

    def prepare(self, home, free, handles):
        from . import jquants_light_activation as light

        for path in (home, free, light.bridge.collector.BASE, Path(__file__).resolve().parents[2]):
            ensure(not self.directory.is_relative_to(path)
                   and not path.is_relative_to(self.directory))
        self.fd = light._open(self.stack, self.directory, fcntl.LOCK_EX)
        self.identity = light._identity(self.directory, self.fd)
        ensure(all(not os.path.samestat(os.fstat(fd), os.fstat(self.fd)) for _, fd in handles))
        self.original = self.source.lstat()
        ensure(self.original.st_size <= 4096)
        self.raw = light.read(self.fd, self.source.name)
        if re.fullmatch(rb"[0-9a-f]{64}\n?", self.raw):
            seal = self.raw.decode().strip()
        else:
            record = light.catalog._loads_strict_json(self.raw)
            seal = record["seal"]
            ensure(re.fullmatch(SHA, seal) and self.raw == receipt(record))
        self.check()
        if self.target:
            ensure(len(os.fsencode(self.target.name)) <= os.fpathconf(self.fd, "PC_NAME_MAX"))
            self.pending = install(self.fd, PENDING, (seal + "\n").encode())
        return seal

    def check(self):
        from . import jquants_light_activation as light

        ensure(light._identity(self.directory, self.fd) == self.identity)
        ensure(os.path.samestat(self.source.lstat(), self.original)
               and light.read(self.fd, self.source.name) == self.raw)
        for name in [TEMP, PENDING] + ([self.target.name] if self.target else []):
            try:
                st = os.stat(name, dir_fd=self.fd, follow_symlinks=False)
            except FileNotFoundError:
                ensure(name != PENDING or self.pending is None)
            else:
                ensure(name == PENDING and self.pending and os.path.samestat(st, self.pending))

    def publish(self, data):
        from . import jquants_light_activation as light

        self.check()
        st = install(self.fd, self.target.name, data)
        ensure(os.path.samestat(st, self.target.lstat())
               and light.read(self.fd, self.target.name) == data)
        os.unlink(PENDING, dir_fd=self.fd)
        try:
            os.fsync(self.fd)
        except OSError:
            create(self.fd, PENDING, b"ERROR\n")
            raise


def receipt(result):
    from . import jquants_light_activation as light

    fields = {k: result[k] for k in ("seal", "anchor", "free_head", "head", "floor", "status")}
    ensure(fields["status"] in ("INITIALIZED", "UPDATED", "NO_OP", "COMPLETED", "HELD", "NOOP"))
    for key in ("seal", "anchor", "free_head", "head"):
        if key != "head" or fields[key] is not None:
            ensure(re.fullmatch(SHA, fields[key]))
    light.day(fields["floor"])
    ensure(fields["seal"] == light._hash([fields["anchor"], fields["head"]]))
    return light.encode(fields)


def execute(args):
    if args == ["check"]:
        system()
        return "READY_FOR_ADMIN_REVIEW"
    action, home, *paths = args
    ensure((action == "plan" and len(paths) <= 1)
           or (action in ("init", "acquire", "learn") and len(paths) == 2 and all(paths)))
    system()
    from . import jquants_light_activation as light
    with ExitStack() as stack:
        # Keep the independent lock until publication, beyond run's own locks.
        admin = Ledger(stack, paths[0], paths[1] if len(paths) == 2 else None) if paths else None
        result = light.run(absolute(home), action, clock=clock, system=system, admin=admin,
                           connect=light.daily_connection if action == "acquire" else None)
        if action == "plan":
            return json.dumps({k: result[k] for k in (
                "status", "through", "earliest", "windows", "seal", "anchor", "floor", "free_head", "head")})
        admin.publish(receipt(result))
        return result["status"]


def main(argv=None):
    try:
        with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
            output = execute(sys.argv[1:] if argv is None else argv)
    except Blocked:
        print("BLOCKED")
        return 2
    except (Exception, KeyboardInterrupt, SystemExit):
        print("ERROR")
        return 1
    print(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
