"""End-to-end tests with one IOC connected to multiple OPC UA servers.

The IOC has one session (with one subscription) per server and loads the same
set of records (test_multi.db) for each, with the server label as prefix
("A:", "B:"). Each server instance publishes its name ("e2e server A#1",
with a counter incremented on every start) in the node Sim.ServerName, so
that the tests can check which server (and which instance of it) a record
talks to.

The tests check that the sessions are independent, and the behavior when
servers are shut down and restarted: a restarted server is a new server
instance (fresh address space with initial values, no sessions or
subscriptions), so the IOC has to create a new session and subscription,
read the initial values again and write the values of bini=write records.
"""

import os
import sys
from collections.abc import Generator
from contextlib import ExitStack
from pathlib import Path
from time import monotonic, sleep

import pytest
from epics import caput, get_pv

from opcua_test_server import OpcuaTestServer
from test_opcua import (
    DiagIOC,
    caget,
    fresh_ca_context,
    wait_for_change,
    wait_for_server_value,
    wait_for_value,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

# Server labels (record name prefixes) and their ports
# (not 4840, which is used by the other tests)
SERVER_PORTS = {"A": 4841, "B": 4842}

# Time allowed for (re)connecting and setting up the subscription
# (the IOC retries connecting every opcua_ConnectTimeout = 5 s)
CONNECT_TIMEOUT = 30.0
# Time allowed for detecting a lost connection
DISCONNECT_TIMEOUT = 20.0

INVALID = 3
NO_ALARM = 0

# Initial values on the test server
INITIAL_INT32 = -2147483648  # Sim.TestVarInt32
INITIAL_INT16 = -32768  # Sim.TestVarInt16
INITIAL_WRITE_BINI = -71  # Sim.VarCheckInt16WriteBini
LIVE_CHECK = 42  # Sim.LastPVLiveCheck


def posix(path: Path | str) -> str:
    """Path with forward slashes (iocsh treats backslashes as escapes; fine on Windows)."""
    return Path(path).as_posix()


class ServerControl:
    """One test server (label and port) that can be shut down and restarted.

    Every start creates a new server instance.
    """

    def __init__(self, label: str, port: int) -> None:  # noqa: D107
        self.label = label
        self.port = port
        self.starts = 0
        self.server: OpcuaTestServer | None = None

    @property
    def name(self) -> str:
        """Name of the current (or last) server instance."""
        return f"e2e server {self.label}#{self.starts}"

    def nodeid(self, name: str) -> str:
        return f"ns={self.server.idx};s=Sim.{name}"

    def start(self) -> OpcuaTestServer:
        assert self.server is None, f"server {self.label} is already running"
        self.starts += 1
        server = OpcuaTestServer(endpoint=f"opc.tcp://0.0.0.0:{self.port}",
                                 server_name=self.name)
        server.__enter__()
        self.server = server
        return server

    def stop(self) -> None:
        """Shut the server down (closing all client connections)."""
        server, self.server = self.server, None
        assert server is not None, f"server {self.label} is not running"
        server.__exit__(None, None, None)
        assert server.exception is None

    def restart(self) -> OpcuaTestServer:
        self.stop()
        return self.start()

    def read(self, name: str):
        return self.server.read_server_value(self.nodeid(name))

    def write(self, name: str, value) -> None:
        self.server.write_server_value(self.nodeid(name), value)


def write_startup_script(directory: Path, servers: dict[str, ServerControl]) -> Path:
    lines = [
        'cd "$(OPCUA_TEST_TOP)"',
        'dbLoadDatabase("dbd/opcuaTestIoc.dbd")',
        "opcuaTestIoc_registerRecordDeviceDriver(pdbbase)",
    ]
    for label, srv in servers.items():
        session, subscription = f"OPC{label}", f"SUB{label}"
        lines += [
            f'opcuaSession("{session}", "opc.tcp://127.0.0.1:{srv.port}")',
            f'opcuaSubscription("{subscription}", "{session}", 100)',
            f'opcuaOptions("{session}", "sec-mode=None")',
            f'opcuaOptions("{session}", "debug=$(OPCUA_DEBUG=0)")',
            f'dbLoadRecords("end2endTest/ioc/test_multi.db", '
            f'"P={label}:,SESS={session},OPCSUB={subscription},NS=2")',
        ]
    lines.append("iocInit()")
    script = directory / "st_multi.cmd"
    script.write_text("\n".join(lines) + "\n")
    return script


class MultiServerSetup:
    """Test servers and the IOC connected to all of them."""

    def __init__(self, directory: Path, executable: Path, stack: ExitStack) -> None:  # noqa: D107
        self.directory = directory
        self.executable = executable
        self.stack = stack
        self.servers = {label: ServerControl(label, port)
                        for label, port in SERVER_PORTS.items()}
        self.ioc: DiagIOC | None = None

    def __getitem__(self, label: str) -> ServerControl:
        return self.servers[label]

    def start_ioc(self) -> DiagIOC:
        script = write_startup_script(self.directory, self.servers)
        self.ioc = DiagIOC(str(script), executable=str(self.executable))
        self.stack.enter_context(self.ioc)
        self.ioc.wait_for_output("iocRun")
        return self.ioc

    def start(self, *labels: str) -> DiagIOC:
        """Start the given servers (default: all), then the IOC."""
        for label in labels or self.servers:
            self.servers[label].start()
        ioc = self.start_ioc()
        for label in labels or self.servers:
            wait_until_connected(self.servers[label])
        return ioc

    def stop_servers(self) -> None:
        for srv in self.servers.values():
            if srv.server is not None:
                srv.stop()


@pytest.fixture
def multi(monkeypatch, tmp_path) -> Generator[MultiServerSetup]:
    """Test servers A and B (not started) and the IOC connected to them."""
    monkeypatch.setenv("OPCUA_TEST_TOP", posix(REPO_ROOT))
    monkeypatch.setenv("OPCUA_DEBUG", os.environ.get("OPCUA_DEBUG", "1"))
    # Fresh iocsh history file for each IOC (with readline, overwriting an
    # existing history file fails on Windows, and iocsh reports an ERROR)
    monkeypatch.setenv("EPICS_IOCSH_HISTFILE", posix(tmp_path / "iocsh_history"))
    exe_suffix = ".exe" if sys.platform == "win32" else ""
    executable = REPO_ROOT / "bin" / os.environ["EPICS_HOST_ARCH"] / f"opcuaTestIoc{exe_suffix}"

    fresh_ca_context()
    setup = None
    try:
        with ExitStack() as stack:
            # The IOC (entered later) exits before the servers are stopped
            stack.callback(lambda: setup.stop_servers())
            setup = MultiServerSetup(tmp_path, executable, stack)
            yield setup
    finally:
        # pytest only shows this for failing tests
        if setup is not None and setup.ioc is not None:
            print("=== IOC output:")
            print(setup.ioc.output)


def wait_until_connected(srv: ServerControl) -> None:
    """Wait for the IOC to be connected to the current instance of the server.

    The monitored items must be established (LiveCheck only gets its value
    through the subscription), and the initial read must be done.
    """
    p = f"{srv.label}:"
    assert wait_for_value(f"{p}LiveCheck", LIVE_CHECK, timeout=CONNECT_TIMEOUT), \
        f"IOC did not connect to {srv.name} (no subscription update for {p}LiveCheck)"
    assert wait_for_value(f"{p}Name", srv.name, timeout=CONNECT_TIMEOUT), \
        f"{p}Name is {caget(p + 'Name')!r}, expected {srv.name!r}"
    assert wait_for_value(f"{p}Name.SEVR", NO_ALARM, timeout=CONNECT_TIMEOUT)
    sessions = srv.server.client_sessions()
    assert len(sessions) == 1, f"expected one client session on {srv.name}, got {sessions}"


def wait_until_disconnected(label: str) -> None:
    p = f"{label}:"
    for pv in ("Name", "Ramp", "Int32", "Int16Read"):
        assert wait_for_value(f"{p}{pv}.SEVR", INVALID, timeout=DISCONNECT_TIMEOUT), \
            f"{p}{pv} did not go INVALID after server {label} was shut down"


def assert_updating(label: str) -> None:
    """Subscription updates are coming in (the ramp changes every second)."""
    pv = f"{label}:Ramp"
    prev = caget(pv)
    for _ in range(2):
        now = wait_for_change(pv, prev, timeout=5.0)
        assert now != prev, f"no subscription updates for {pv}"
        prev = now
    assert caget(f"{pv}.SEVR") == NO_ALARM


def arm_live_check(label: str) -> None:
    """Reset LiveCheck (in the IOC and on the server).

    After a restart, it only becomes 42 again through the new subscription.
    """
    assert caput(f"{label}:LiveCheck", 0, wait=True)
    assert wait_for_value(f"{label}:LiveCheck", 0)


class SeverityRecorder:
    """Records all alarm severities of a PV (through a CA monitor)."""

    def __init__(self, pv_name: str) -> None:  # noqa: D107
        self.severities: list[int] = []
        self.pv = get_pv(pv_name, form="time", auto_monitor=True)
        assert self.pv.wait_for_connection(timeout=5.0)
        self.pv.add_callback(self._on_change, run_now=True)

    def _on_change(self, severity=None, **_kw) -> None:
        self.severities.append(severity)

    def assert_never(self, severity: int) -> None:
        assert self.severities, f"no updates received for {self.pv.pvname}"
        assert severity not in self.severities, \
            f"{self.pv.pvname} had severity {severity}: {self.severities}"


class TestMultipleServers:
    def test_sessions_connect_to_own_server(self, multi) -> None:
        ioc = multi.start()
        for label, srv in multi.servers.items():
            assert caget(f"{label}:Name") == srv.name
            assert caget(f"{label}:Int32") == INITIAL_INT32
            assert caget(f"{label}:Int32Out") == INITIAL_INT32  # bini=read
            assert wait_for_value(f"{label}:Int16Read", INITIAL_INT16)
            assert srv.read("VarCheckInt16WriteBini") == 7  # bini=write
            assert_updating(label)

        ioc.exit()
        assert not ioc.is_running()

    def test_write_to_own_server(self, multi) -> None:
        multi.start()
        a, b = multi["A"], multi["B"]

        assert caput("A:Int32Out", 1111, wait=True)
        assert wait_for_server_value(a.server, a.nodeid("TestVarInt32"), 1111, timeout=5.0)
        assert caput("B:Int32Out", 2222, wait=True)
        assert wait_for_server_value(b.server, b.nodeid("TestVarInt32"), 2222, timeout=5.0)

        # Each value is only written to its server, and comes back through its subscription
        assert a.read("TestVarInt32") == 1111
        assert wait_for_value("A:Int32", 1111, timeout=5.0)
        assert wait_for_value("B:Int32", 2222, timeout=5.0)

    def test_server_side_change(self, multi) -> None:
        multi.start()
        a, b = multi["A"], multi["B"]

        # Monitored item (subscription)
        b.write("TestVarInt32", 333)
        assert wait_for_value("B:Int32", 333, timeout=5.0)
        # Periodic read (session)
        a.write("TestVarInt16", 444)
        assert wait_for_value("A:Int16Read", 444, timeout=5.0)

        # The records of the other server are not affected
        assert caget("A:Int32") == INITIAL_INT32
        assert caget("B:Int16Read") == INITIAL_INT16


class TestServerRestart:
    def test_shutdown_one_server(self, multi) -> None:
        multi.start()
        b_sevr = SeverityRecorder("B:Name.SEVR")

        multi["A"].stop()
        wait_until_disconnected("A")
        # A write to the disconnected server fails
        caput("A:Int32Out", 5, wait=True, timeout=10.0)
        assert wait_for_value("A:Int32Out.SEVR", INVALID, timeout=5.0)

        # The session to server B is not affected
        assert_updating("B")
        assert caput("B:Int32Out", 2222, wait=True)
        assert wait_for_value("B:Int32", 2222, timeout=5.0)
        assert caget("B:Int32Out.SEVR") == NO_ALARM
        assert caget("B:Int16Read.SEVR") == NO_ALARM
        b_sevr.assert_never(INVALID)

    def test_restart_one_server(self, multi) -> None:
        multi.start()
        a, b = multi["A"], multi["B"]
        b_sevr = SeverityRecorder("B:Name.SEVR")

        # Change the state of server A through the IOC
        assert caput("A:Int32Out", 777, wait=True)
        assert caput("A:WriteBini", 55, wait=True)
        assert wait_for_server_value(a.server, a.nodeid("VarCheckInt16WriteBini"), 55, timeout=5.0)
        assert wait_for_value("A:Int32", 777, timeout=5.0)
        arm_live_check("A")

        a.stop()
        wait_until_disconnected("A")
        a.start()
        wait_until_connected(a)
        assert a.name == "e2e server A#2"

        # Values are read from the new server instance (bini=read)
        assert wait_for_value("A:Int32", INITIAL_INT32, timeout=5.0)
        assert wait_for_value("A:Int32Out", INITIAL_INT32, timeout=5.0)
        assert wait_for_value("A:Int16Read", INITIAL_INT16, timeout=5.0)
        assert caget("A:Int16Read.SEVR") == NO_ALARM
        # bini=write: the IOC's value is written to the new server instance
        assert wait_for_server_value(a.server, a.nodeid("VarCheckInt16WriteBini"), 55, timeout=5.0)
        assert_updating("A")

        # Writing to the new server instance works
        assert caput("A:Int32Out", 888, wait=True)
        assert wait_for_server_value(a.server, a.nodeid("TestVarInt32"), 888, timeout=5.0)
        assert wait_for_value("A:Int32", 888, timeout=5.0)
        assert caget("A:Int32Out.SEVR") == NO_ALARM

        # The session to server B was not affected
        assert caget("B:Name") == b.name
        assert len(b.server.client_sessions()) == 1
        assert_updating("B")
        b_sevr.assert_never(INVALID)

    def test_write_while_server_down(self, multi) -> None:
        multi.start()
        a = multi["A"]
        arm_live_check("A")

        a.stop()
        wait_until_disconnected("A")
        caput("A:Int32Out", 5, wait=True, timeout=10.0)
        assert wait_for_value("A:Int32Out.SEVR", INVALID, timeout=5.0)
        caput("A:WriteBini", 66, wait=True, timeout=10.0)

        a.start()
        wait_until_connected(a)
        # The failed write is not repeated: bini=read gets the server's value
        assert wait_for_value("A:Int32Out", INITIAL_INT32, timeout=5.0)
        assert wait_for_value("A:Int32Out.SEVR", NO_ALARM, timeout=5.0)
        assert a.read("TestVarInt32") == INITIAL_INT32
        # bini=write: the value set while disconnected is written on reconnect
        assert wait_for_server_value(a.server, a.nodeid("VarCheckInt16WriteBini"), 66, timeout=5.0)

    def test_quick_restart(self, multi) -> None:
        """Restart a server without waiting for the IOC to notice the shutdown."""
        multi.start()
        a = multi["A"]
        arm_live_check("A")

        a.restart()
        wait_until_connected(a)
        assert wait_for_value("A:Int32", INITIAL_INT32, timeout=5.0)
        assert_updating("A")
        assert_updating("B")

    def test_restart_all_servers(self, multi) -> None:
        multi.start()
        for label in multi.servers:
            arm_live_check(label)

        for srv in multi.servers.values():
            srv.stop()
        for label in multi.servers:
            wait_until_disconnected(label)

        # Restart in reverse order
        for srv in reversed(multi.servers.values()):
            srv.start()
        for label, srv in multi.servers.items():
            wait_until_connected(srv)
            assert srv.name == f"e2e server {label}#2"
            assert_updating(label)

    def test_repeated_restarts(self, multi) -> None:
        """Restart the servers alternately, the other one keeps running."""
        multi.start()
        for cycle in range(2):
            for label, srv in multi.servers.items():
                other = next(o for o in multi.servers if o != label)
                arm_live_check(label)
                other_sevr = SeverityRecorder(f"{other}:Name.SEVR")

                srv.stop()
                wait_until_disconnected(label)
                srv.start()
                wait_until_connected(srv)
                assert srv.name == f"e2e server {label}#{cycle + 2}"

                assert caput(f"{label}:Int32Out", 1000 + cycle, wait=True)
                assert wait_for_server_value(srv.server, srv.nodeid("TestVarInt32"),
                                             1000 + cycle, timeout=5.0)
                assert_updating(label)
                assert_updating(other)
                other_sevr.assert_never(INVALID)

    def test_server_down_at_ioc_start(self, multi) -> None:
        multi.start("A")
        b = multi["B"]

        # The session to B keeps trying to connect, A is working
        sleep(2.0)
        for pv in ("Name", "Int32", "Int16Read"):
            assert caget(f"B:{pv}.SEVR") == INVALID
        assert_updating("A")

        b.start()
        wait_until_connected(b)
        assert caget("B:Int32") == INITIAL_INT32
        assert wait_for_server_value(b.server, b.nodeid("VarCheckInt16WriteBini"), 7, timeout=5.0)
        assert_updating("B")
        assert_updating("A")

    @pytest.mark.parametrize("down", [("A",), ("A", "B")], ids=["one-down", "all-down"])
    def test_ioc_exit_with_server_down(self, multi, down) -> None:
        ioc = multi.start()
        for label in down:
            multi[label].stop()
        for label in down:
            wait_until_disconnected(label)

        # Let the IOC go through a few reconnect attempts
        sleep(6.0)
        start = monotonic()
        ioc.exit()
        assert not ioc.is_running()
        assert monotonic() - start < ioc.exit_timeout
