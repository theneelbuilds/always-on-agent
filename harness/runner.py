"""The runner: the only place the agent runs. In Docker it has its
own container, with the workspace and the agent's home, and nothing else: no
database, no Telegram token, no keys of yours.

The worker connects, sends the agent's arguments as one JSON line, and from then
on the connection is the agent process's stdin and stdout. {"type":
"close_stdin"} closes its stdin (the turn is over); hanging up cancels it, tools
and all.

    uv run python -m harness.runner
"""

import json
import os
import signal
import socket
import socketserver
import subprocess
import threading

from harness.agent import (
    AGENT,
    CMD,
    WORKSPACE,
    agent_env,
    prepare_home,
    trust_workspace,
)
from harness.backends import supervise

HOST = os.environ.get(
    "RUNNER_HOST", "127.0.0.1"
)  # 0.0.0.0 in Docker (compose network only)


class Run(socketserver.StreamRequestHandler):
    def handle(self):
        args = json.loads(self.rfile.readline())
        trust_workspace()
        prepare_home()
        proc = subprocess.Popen(
            [CMD, *args],
            cwd=WORKSPACE,
            env=agent_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,  # its own group, so we can kill its tools too
        )
        print(f"runner: {AGENT} started (pid {proc.pid})")
        stdin = proc.stdin
        stdout = proc.stdout
        stderr = proc.stderr
        assert stdin is not None
        assert stdout is not None
        assert stderr is not None

        def to_proc():  # worker -> agent
            try:
                for line in self.rfile:
                    if json.loads(line).get("type") == "close_stdin":
                        stdin.close()
                    else:
                        stdin.write(line)
                        stdin.flush()
            except (BrokenPipeError, OSError):
                pass
            # The worker hung up. If the agent is still going, that's a cancel
            # (timeout): kill it and anything it started, even if it's silent.
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass

        def forward_stderr():
            try:
                for line in stderr:
                    self.wfile.write(line)
                    self.wfile.flush()
            except (BrokenPipeError, OSError):
                pass

        threading.Thread(target=to_proc, daemon=True).start()
        threading.Thread(target=forward_stderr, daemon=True).start()

        try:
            for line in stdout:
                self.wfile.write(line)
        finally:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            print(f"runner: {AGENT} finished (exit {proc.returncode})")
            try:  # hang up now: to_proc still holds the socket, so closing alone won't
                self.request.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # the worker already did


supervise()  # the sites' own servers (see backends.py)
socketserver.ThreadingTCPServer.allow_reuse_address = True
print(f"runner: waiting for the worker on {HOST}:9000")
socketserver.ThreadingTCPServer((HOST, 9000), Run).serve_forever()
