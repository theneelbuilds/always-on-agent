"""The runner: the only place the agent runs. In Docker it has its
own container, with the workspace and the agent's home, and nothing else: no
database, no Telegram token, no keys of yours.

The worker connects, sends the agent's arguments as one JSON line, and from then
on the connection is the agent process's stdin and stdout.

    uv run python -m harness.runner
"""

import json
import os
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
        )
        print(f"runner: {AGENT} started (pid {proc.pid})")
        stdin = proc.stdin
        stdout = proc.stdout
        stderr = proc.stderr
        assert stdin is not None
        assert stdout is not None
        assert stderr is not None

        def to_proc():
            try:
                for line in self.rfile:
                    stdin.write(line)
                    stdin.flush()
            except (BrokenPipeError, OSError):
                pass
            finally:
                try:
                    stdin.close()
                except (BrokenPipeError, OSError):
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


supervise()  # the sites' own servers (see backends.py)
socketserver.ThreadingTCPServer.allow_reuse_address = True
print(f"runner: waiting for the worker on {HOST}:9000")
socketserver.ThreadingTCPServer((HOST, 9000), Run).serve_forever()
