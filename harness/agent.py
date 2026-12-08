"""The only engine-specific code. To use Codex (or anything else), rewrite
run_agent(): run a prompt, optionally resume a session, return text + session id.
(Steering is optional: an engine that can't do it just never calls more_messages.)
"""

import json
import os
import queue
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).parents[1]  # the repo
WORKSPACE = ROOT / "agent"  # where the agent works
MEMORY = WORKSPACE / "memory"  # its memory across sessions (see agent/.claude/CLAUDE.md)
# The workspace is a git repo, but its history lives here, outside agent/
# (agent/ itself sits inside this project's repo). GIT_DIR points git at it.
WORKSPACE_GIT = ROOT / "data" / "workspace.git"

# The agent runs in its own container (runner.py); the harness reaches it over
# a socket. Our MCP server is a separate service the agent calls over HTTP.
RUNNER = os.environ.get("RUNNER", "127.0.0.1:9000")
MCP_URL = os.environ.get("MCP_URL", "http://127.0.0.1:8001/mcp")

AGENT = os.environ.get("AGENT", "claude").lower()
if AGENT not in ("claude", "opencode"):
    # A shell (or a tool) may set a generic AGENT of its own. Don't crash the
    # harness over it; fall back to Claude and say so in the logs.
    print(f"agent: AGENT={AGENT!r} is not an engine; using claude", file=sys.stderr)
    AGENT = "claude"

# Added on top of Claude Code's own system prompt. Only the last message of a
# turn reaches the person (see `result`); everything before it stays internal.
APPEND_SYSTEM_PROMPT = """\
You are a personal assistant that the person can reach at any time. You are not \
running all the time: a harness wakes you up for each incoming message or event, \
you handle it in one turn, and then you stop until the next one. The person talks \
to you through a chat app, and they only see the final message of each turn. \
Anything you write before or between tool calls is never shown to them. So make \
your final message a complete answer on its own: what you did, what you found, \
or what you need from them. Write it like a chat message, not a report.

You also have a send_message tool that messages the person immediately, while \
you're still working. Use it for one short heads-up before work that will take \
more than a minute, like web research, building a site or a multi-step task \
("On it, this will take a few minutes."). Skip it for quick answers. Don't \
narrate your steps with it, and don't repeat your final message, which they get \
anyway.

You can wake yourself up later with set_followup: for reminders, or to check \
back on something ("see if the build finished in 20 minutes"). For anything \
that repeats ("every morning", "each Monday") use create_schedule. When a timer \
fires, a fresh session of you gets its prompt. In that turn nobody is waiting \
for your final message and it is never delivered: if the person should hear \
something, say it with send_message. If there is nothing worth telling them, \
stay quiet.

You run on a harness the person installed (github.com/theneelbuilds/always-on-agent). \
For anything about updating yourself (the app, the harness, the agent): a new \
version, what it brings, or doing the update, use the updating skill.

Some actions need the person's approval: they get asked, and your tool call \
waits for their answer. If they say no, don't try to get the same thing done \
another way. Tell them what you couldn't do.

You run on a fast model. Hand heavy work (research, coding, building sites or \
complex HTML, multi-step plans) to the `opus` agent with the Task tool, and do \
the same whenever the person asks for Opus. It doesn't see this chat: brief it \
fully (the goal, what the person said, links, constraints). Before you hand \
off, send a short heads-up with send_message. When it's done, pass its result \
on. Answer everything else yourself. Timers can run on Opus too: set \
model="opus" on set_followup or create_schedule when the job needs it."""

if AGENT == "claude":
    AGENT_HOME = ROOT / "data" / "agent-home"
    TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
    TOKEN_HELP = "Run ./setup to add your Claude login"
    CMD = "claude"
    MODEL_FLAG = ["--model", "sonnet"]
elif AGENT == "opencode":
    AGENT_HOME = ROOT / "data" / "opencode-home"
    TOKEN_ENV = "OPENCODE_API_KEY"
    TOKEN_HELP = "Set OPENCODE_API_KEY in .env"
    CMD = "opencode"
    MODEL_FLAG = ["--model", "opencode/deepseek-v4.1-flash-free"]
else:
    sys.exit(f"Unknown AGENT: {AGENT}. Use 'claude' or 'opencode'.")


# Only the built-in tools the agent needs. Leaving out Claude Code's own
# scheduling/notification tools (CronCreate, ScheduleWakeup, PushNotification...)
# matters: they only live inside one session, so they'd silently never fire.
TOOLS = "Bash,Read,Edit,Write,Grep,Glob,WebSearch,WebFetch,Skill,ToolSearch,Task"


def read_env_file(*names):
    """Read KEY=value (or export KEY=value) lines from .env / .envrc."""
    values = {}
    for name in names:
        path = ROOT / name
        if not path.exists():
            continue
        for line in path.read_text().splitlines():
            line = line.strip().removeprefix("export ").strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip("'\"")
    return values


def mcp_config():
    """Our MCP server (mcp_server.py), started by Claude Code for this run.
    Its tools show up to the agent as mcp__harness__<tool>."""
    return {"mcpServers": {"harness": {"type": "http", "url": MCP_URL}}}


def opencode_config():
    """OpenCode's project config: the same MCP server, and ours only. Written
    into the workspace because OpenCode doesn't take Claude Code's flags."""
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    config = {
        "$schema": "https://opencode.ai/config.json",
        # OpenCode doesn't read .opencode/AGENTS.md by itself, and it doesn't
        # expand Claude Code's @memory/... imports: list them as instructions.
        "instructions": [
            ".opencode/AGENTS.md",
            "memory/instructions.md",
            "memory/index.md",
        ],
        "mcp": {
            "servers": {
                "harness": {
                    "type": "remote",
                    "url": MCP_URL,
                    "oauth": False,
                    "codemode": False,  # plain tools (send_message, ...), like Claude Code sees
                }
            }
        },
    }
    (WORKSPACE / "opencode.json").write_text(json.dumps(config, indent=2) + "\n")


def agent_env():
    """A clean environment: nothing from your shell leaks in, and HOME points at
    the agent's own home, so Claude Code ignores your plugins, skills, MCP, CLAUDE.md."""
    config = {
        **read_env_file(".env", ".envrc"),
        **{k: v for k, v in os.environ.items() if v},
    }  # a blank variable doesn't hide .env
    token = config.get(TOKEN_ENV)
    if not token and AGENT == "claude":
        raise RuntimeError(f"No {TOKEN_ENV}. {TOKEN_HELP}")

    env = {
        # Tools the agent installs go in its own home (a volume), so they
        # survive restarts and image rebuilds without touching the Dockerfile.
        "PATH": f"{AGENT_HOME}/.local/bin:{AGENT_HOME}/.fly/bin:{os.environ['PATH']}",
        "NPM_CONFIG_PREFIX": f"{AGENT_HOME}/.local",  # npm install -g lands there too
        "HOME": str(AGENT_HOME),
        "LANG": os.environ.get("LANG", "en_US.UTF-8"),
        "TERM": os.environ.get("TERM", "xterm-256color"),
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
        "TZ": os.environ.get("TZ", "UTC"),  # the person's timezone, for "at 6pm"
        "DISABLE_AUTOUPDATER": "1",  # don't install updates into the agent's home
        # Where the agent's sites are reachable (the sites skill prints links with it).
        "SITES_URL": config.get("SITES_URL", "http://127.0.0.1:8080"),
        # The secrets page, for links when the agent needs a key (secrets skill).
        "SECRETS_URL": config.get("SECRETS_URL", "http://127.0.0.1:8081"),
        # Plain `git` in agent/ uses the workspace repo. (No Github login: the harness pushes the backup, see commit.py)
        "GIT_DIR": str(WORKSPACE_GIT),
        "GIT_WORK_TREE": str(WORKSPACE),
        "MCP_TOOL_TIMEOUT": "600000",  # let `approve` wait for the person (ms)
        "MCP_URL": MCP_URL,  # OpenCode reads it from its config (opencode_config)
    }
    if token:  # a free OpenCode model needs no key
        env[TOKEN_ENV] = token
    if AGENT == "claude":
        env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
        # Let background subagents run up to 30 min after a turn before
        # stopping them (Claude Code's default is 10 min).
        env["CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"] = "1800000"
    return env


def git(*args):
    """Run git on the workspace repo (from the harness side, not as the agent)."""
    env = {**os.environ, "GIT_DIR": str(WORKSPACE_GIT), "GIT_WORK_TREE": str(WORKSPACE)}
    return subprocess.run(
        ["git", *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def prepare_repo():
    """Create the workspace repo the first time."""
    if not (WORKSPACE_GIT / "HEAD").exists():
        git("init", "-q", "-b", "main")
        git("config", "user.name", "agent")
        git("config", "user.email", "agent@localhost")
        # Never commit things that look like secrets, whatever the agent writes.
        # history/ is the conversation log, which has its own repo (history.py), and
        # uploads/ holds files you sent: often big, often private, so not backed up.
        (WORKSPACE_GIT / "info" / "exclude").write_text(
            ".env*\n*.key\nsecrets/\nhistory/\nuploads/\n"
        )


def parse_usage(data):
    if AGENT == "claude":
        usage = data.get("usage", {})
        return {
            "input_tokens": usage.get("input_tokens", 0)
            + usage.get("cache_creation_input_tokens", 0)
            + usage.get("cache_read_input_tokens", 0),
            "output_tokens": usage.get("output_tokens", 0),
            "cost_usd": data.get("total_cost_usd"),
        }
    else:
        tokens = data.get("tokens", {})
        cache = tokens.get("cache", {})
        return {
            "input_tokens": tokens.get("input", 0) + cache.get("read", 0),
            "output_tokens": tokens.get("output", 0) + tokens.get("reasoning", 0),
            "cost_usd": data.get("cost"),
        }


def trust_workspace():
    """Claude Code ignores a project's .claude/settings.json until you accept a one-time "trust this folder" dialog. This is the agent's own home, so we record that answer for it directly.

    Claude Code keeps this in $HOME/.claude.json. OpenCode has its own config
    and state under the home (opencode.json in the workspace, and
    ~/.config/opencode + ~/.local/share/opencode), so there's nothing to do."""
    if AGENT != "claude":
        return
    path = AGENT_HOME / ".claude.json"
    data = json.loads(path.read_text()) if path.exists() else {}
    project = data.setdefault("projects", {}).setdefault(str(WORKSPACE), {})
    if not project.get("hasTrustDialogAccepted"):
        project["hasTrustDialogAccepted"] = True
        path.write_text(json.dumps(data, indent=2))


def prepare_home():
    """Runs in the runner before each turn: the agent's home and memory files."""
    AGENT_HOME.mkdir(parents=True, exist_ok=True)
    WORKSPACE.mkdir(exist_ok=True)
    trust_workspace()
    prepare_repo()
    # Start with empty memory files the first time; the agent fills them in.
    (MEMORY / "notes").mkdir(parents=True, exist_ok=True)
    for name, heading in [
        ("instructions.md", "# Standing orders"),
        ("index.md", "# Memory index"),
    ]:
        if not (MEMORY / name).exists():
            (MEMORY / name).write_text(heading + "\n")


def run_agent(
    prompt,
    session_id=None,
    more_messages=lambda: [],
    model="sonnet",
    tools=TOOLS,
    system=APPEND_SYSTEM_PROMPT,
    harness=True,
    extra=(),
    on_event=None,
):
    """Run one turn on `model` ('sonnet' or 'opus'). session_id=None starts a new session, otherwise resumes it (keep one model per session).
    For site chats (web/sites.py): harness=False leaves out our MCP tools and approvals, extra adds CLI arguments, and on_event sees every line.

    Steering: while the turn runs we call more_messages() about once a second.
    Any texts it returns are written to the running process, and Claude reads
    them at its next step, so the user can redirect a turn that's in progress."""
    # stream-json in both directions: user messages go in on stdin as JSON
    # lines, and events come out on stdout as JSON lines. The process lives
    # until we close stdin.
    if AGENT == "claude":
        command = [
            "-p",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
            "--model",
            model,
            "--tools",
            tools,
            "--append-system-prompt",
            system,
            # Auto mode: a classifier lets ordinary commands run and blocks risky ones. Writes to outside systems (the "ask" list in agent/.claude/settings.json) always go to the person, through our MCP server (approve in mcp_server.py).
            "--permission-mode",
            "auto",
        ]
        if harness:
            # Our MCP tools, and approvals: writes to outside systems (the "ask" list in agent/.claude/settings.json) always go to the person, through our MCP server (approve in mcp_server.py).
            command += [
                "--mcp-config",
                json.dumps(mcp_config()),
                "--permission-prompt-tool",
                "mcp__harness__approve",
            ]
        command += list(extra)
        # What the agent may do without asking lives in agent/.claude/settings.json.
        if session_id:
            command += ["--resume", session_id]
        # Claude runs in the runner container. We send it the arguments, and from then on the socket is claude's stdin (to it) and stdout (from it).
        host, port = RUNNER.split(":")
        sock = socket.create_connection((host, int(port)))
        stdin, stdout = sock.makefile("w"), sock.makefile("r")
        stdin.write(json.dumps(command) + "\n")

        def send(text):
            if not stdin.closed:
                stdin.write(
                    json.dumps(
                        {"type": "user", "message": {"role": "user", "content": text}}
                    )
                    + "\n"
                )
                stdin.flush()

        lines = queue.Queue()

        def read_stdout():
            for line in iter(stdout.readline, ""):
                lines.put(line)
            lines.put(None)

        threading.Thread(target=read_stdout, daemon=True).start()

        send(prompt)
        # 30 minutes: enough for a long task handed to Opus (see agent/.claude/agents).
        results, last_check, deadline, stdin_open = [], 0, time.time() + 1800, True
        context_tokens = 0  # size of the conversation at the latest model call

        while True:
            if stdin_open and time.time() - last_check >= 1:
                for text in more_messages():
                    send(text)
                last_check = time.time()

            if time.time() > deadline:
                # Hang up, and the runner kills claude. shutdown() first: close()
                # alone waits for the makefile() streams, so the runner never notices.
                sock.shutdown(socket.SHUT_RDWR)
                sock.close()
                raise RuntimeError("agent timed out")

            try:
                line = lines.get(timeout=0.2)
            except queue.Empty:
                continue

            if line is None:
                break

            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue

            if on_event:
                on_event(event)

            if event["type"] == "assistant" and event["message"].get("usage"):
                u = event["message"]["usage"]
                context_tokens = (
                    u["input_tokens"]
                    + u.get("cache_creation_input_tokens", 0)
                    + u.get("cache_read_input_tokens", 0)
                    + u["output_tokens"]
                )
            if event.get("type") == "result":
                results.append(
                    event
                )
                # The turn is over: closing stdin tells the agent to exit. (A
                # message that slipped in just before this still gets its own result.)
                if stdin_open:
                    stdin.write(json.dumps({"type": "close_stdin"}) + "\n")
                    stdin.flush()
                    stdin_open = False
        sock.close()
        if not results:
            raise RuntimeError("agent exited without a result")
        if results[-1].get("is_error"):
            error = results[-1].get("result") or "; ".join(results[-1].get("errors", []))
            # The saved session is gone (deleted, or a different machine): start fresh.
            if session_id and "No conversation found" in error:
                print("agent: session not found, starting a new one")
                return run_agent(
                    prompt,
                    None,
                    more_messages,
                    model,
                    tools,
                    system,
                    harness,
                    extra,
                    on_event,
                )
            raise RuntimeError(error)

        usage = [r["usage"] for r in results if "usage" in r]

        return {
            "text": "\n\n".join(r.get("result", "") for r in results),
            "session_id": results[-1]["session_id"],
            "cost_usd": sum(r.get("total_cost_usd") or 0 for r in results),
            "input_tokens": sum(
                u.get("input_tokens", 0)
                + u.get("cache_creation_input_tokens", 0)
                + u.get("cache_read_input_tokens", 0)
                for u in usage
            ),
            "output_tokens": sum(u.get("output_tokens", 0) for u in usage),
            "context_tokens": context_tokens,
        }

    else:
        prepare_home()  # OpenCode doesn't go through the runner, so do its setup here
        opencode_config()
        command = [
            CMD,
            "run",
            "--format",
            "json",
            *MODEL_FLAG,
            "--auto",  # like Claude Code's auto mode: allow what isn't denied
        ]
        if session_id:
            command += ["--session", session_id]
        else:
            command += ["--archived"]
        # OpenCode has no flag for an extra system prompt, so it goes at the
        # start of the first message of a session.
        command.append(
            f"{system.strip()}\n\n{prompt}" if system and session_id is None else prompt
        )

        # Its own process group, so a timeout can kill opencode and its tools
        # (not just opencode), the same way the runner does for Claude Code.
        proc = subprocess.Popen(
            command,
            cwd=WORKSPACE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=agent_env(),
            start_new_session=True,
        )
        try:
            stdout, stderr = proc.communicate(timeout=1800)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            raise RuntimeError("agent timed out")

        if proc.returncode != 0:
            raise RuntimeError(stderr or stdout)

        # Parse streaming JSON: step_finish has the tokens/cost/sessionID
        last_finish = None
        text = ""

        for line in stdout.strip().split("\n"):
            line = line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue

            if parsed.get("type") == "text" and parsed.get("part", {}).get("text"):
                text = parsed["part"]["text"]

            if parsed.get("type") == "step_finish":
                last_finish = parsed

        if not last_finish:
            raise RuntimeError("No step_finish event from opencode")

        part = last_finish.get("part", {})
        usage_data = parse_usage(part)

        return {
            "text": text,
            "session_id": last_finish["sessionID"],
            **usage_data,
        }


if __name__ == "__main__":
    print(run_agent(" ".join(sys.argv[1:]) or input("Enter your prompt> ")))
