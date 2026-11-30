"""No test reaches the network, and CI hands the tests no secret (AGENTS.md: "None runs in CI or in a test"). A server the test process itself runs on 127.0.0.1 is not the network: the external adapter's http tests serve their fake assistant there."""

import os
import re
import subprocess
import sys
from pathlib import Path

from conftest import CHECKOUT

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
INNER = "AGENTKIT_SOCKETS_BLOCKED"
# Put first on the PYTHONPATH of the inner suite: every network socket call is logged, then refused. The one exception is a server of the test process itself on 127.0.0.1: the external adapter's http form is tested against one (`tests/test_external_adapter.py`). A connection to 127.0.0.1 is allowed only to a port a socket of the same process is bound to, so that a proxy or any other service listening on the loopback interface stays blocked; the allowed calls are logged apart.
BLOCK_SOCKETS = '''
import os, socket, sys, weakref

_log = os.environ["AGENTKIT_SOCKET_LOG"]
with open(os.environ["AGENTKIT_SOCKET_HOOK"], "a", encoding="utf-8") as loaded:
    loaded.write(f"{os.getpid()}\\n")

LOOPBACK = "127.0.0.1"
# The sockets this process bound to the loopback address: its own servers.
_bound = weakref.WeakSet()


def _own_server(address):
    if not (isinstance(address, tuple) and len(address) >= 2 and address[0] == LOOPBACK):
        return False
    ports = set()
    for bound in list(_bound):
        try:
            ports.add(bound.getsockname()[1])
        except OSError:
            pass
    return address[1] in ports


def _allowed(event, args):
    """The literal loopback address resolved, or a connection to a server of this same process on it: neither leaves the machine."""
    if event == "socket.getaddrinfo":
        return args[0] in (LOOPBACK, LOOPBACK.encode())
    return args[0].family == socket.AF_INET and _own_server(args[1])


def _hook(event, args):
    if event == "socket.bind" and getattr(args[0], "family", None) == socket.AF_INET and isinstance(args[1], tuple) and args[1][0] == LOOPBACK:
        _bound.add(args[0])
        return
    network = event == "socket.getaddrinfo" or (event == "socket.connect" and args[0].family in (socket.AF_INET, socket.AF_INET6))
    if network and _allowed(event, args):
        with open(_log + ".loopback", "a", encoding="utf-8") as log:
            log.write(f"{event} {(args[0] if event == 'socket.getaddrinfo' else args[1])!r}\\n")
    elif network:
        with open(_log, "a", encoding="utf-8") as log:
            log.write(f"{event} {args[1:]!r}\\n")
        raise OSError(f"agentkit tests block the network: {event}")


sys.addaudithook(_hook)
'''


def test_the_whole_suite_runs_with_every_socket_blocked_and_attempts_no_network_call(tmp_path):
    if os.environ.get(INNER) == "1":
        return  # the inner run of this same test
    blocker = tmp_path / "blocker"
    blocker.mkdir()
    (blocker / "sitecustomize.py").write_text(BLOCK_SOCKETS, encoding="utf-8")
    log = tmp_path / "sockets.log"
    hook = tmp_path / "hook.log"
    # The inner run starts in `tmp_path`: it gets the checkout as an absolute path.
    env = dict(os.environ, AGENTKIT_SOCKET_LOG=str(log), AGENTKIT_SOCKET_HOOK=str(hook), HYPOTRAIL_CHECKOUT=str(CHECKOUT), **{INNER: "1"})
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(blocker), os.environ.get("PYTHONPATH")]))
    result = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(ROOT / "tests")], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=900)
    assert hook.is_file(), "the socket hook did not load in the inner run"
    attempts = log.read_text(encoding="utf-8").splitlines() if log.is_file() else []
    assert attempts == []
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    # The http tests ran under the block, against the test process's own loopback servers only.
    loopback = Path(str(log) + ".loopback")
    assert loopback.is_file() and all("127.0.0.1" in line for line in loopback.read_text(encoding="utf-8").splitlines())


def test_the_ci_workflow_passes_no_secret():
    text = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
    assert re.findall(r"secrets\.|ANTHROPIC|API_KEY", text) == []


def test_the_e2e_workflow_passes_no_secret():
    text = (WORKFLOWS / "e2e.yml").read_text(encoding="utf-8")
    assert re.findall(r"secrets\.|ANTHROPIC|API_KEY", text) == []
