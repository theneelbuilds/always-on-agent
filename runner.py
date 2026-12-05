"""The runner: the only place the agent (claude) runs. In Docker it has its
own container, with the workspace and the agent's home, and nothing else: no
database, no Telegram token, no keys of yours.

The worker connects, sends claude's arguments as one JSON line, and from then
on the connection is claude's stdin and stdout.

    uv run runner.py
"""

import json
import os
import socketserver
import subprocess
import threading

from agent import AGENT, CMD, WORKSPACE, agent_env, trust_workspace

HOST = os.environ.get(
    "RUNNER_HOST", "127.0.0.1"
)  # 0.0.0.0 in Docker (compose network only)


class Run(socketserver.StreamRequestHandler):
    def handle(self):
        args = json.loads(self.rfile.readline())
        trust_workspace()
        proc = subprocess.Popen(
            [CMD, *args],
            cwd=WORKSPACE,
            env=agent_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        print(f"runner: {AGENT} started (pid {proc.pid})")

        def to_proc():
            for line in self.rfile:
                proc.stdin.write(line)
                proc.stdin.flush()
            proc.stdin.close()

        threading.Thread(target=to_proc, daemon=True).start()

        try:
            for line in proc.stdout:
                self.wfile.write(line)
        finally:
            proc.kill()
            print(f"runner: {AGENT} finished (exit {proc.wait()})")


socketserver.ThreadingTCPServer.allow_reuse_address = True
print(f"runner: waiting for the worker on {HOST}:9000")
socketserver.ThreadingTCPServer((HOST, 9000), Run).serve_forever()
