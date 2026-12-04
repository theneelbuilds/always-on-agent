"""The only engine-specific code. To use Codex (or anything else), rewrite run_agent(): run a prompt, optionally resume a session, return text + session id."""

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parent
WORKSPACE = ROOT / "agent"  # where the agent works

# Support both claude-code and opencode
AGENT = os.environ.get("AGENT", "claude").lower()  # "claude" or "opencode"

if AGENT == "claude":
    AGENT_HOME = ROOT / "data" / "agent-home"
    TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
    TOKEN_HELP = "Run `claude setup-token` and put it in .env"
    CMD = "claude"
    TOOLS = "Bash,Read,Edit,Write,WebSearch,WebFetch,Skill,ToolSearch,Task"
    MODEL_FLAG = ["--model", "sonnet"]
elif AGENT == "opencode":
    AGENT_HOME = ROOT / "data" / "opencode-home"
    TOKEN_ENV = "OPENCODE_API_KEY"
    TOKEN_HELP = "Set OPENCODE_API_KEY in .env"
    CMD = "opencode"
    MODEL_FLAG = ["--model", "opencode/deepseek-v4.1-flash-free"]
else:
    sys.exit(f"Unknown AGENT: {AGENT}. Use 'claude' or 'opencode'.")


def read_env_file(*names):
    """Read KEY=value (or export Key=value) lines from .env / .envrc."""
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


def agent_env():
    """A clean environment: nothing from your shell leaks in, and HOME points at the agent's own home."""

    token = os.environ.get(TOKEN_ENV) or read_env_file(".env", "envrc").get(TOKEN_ENV)
    if not token:
        sys.exit(f"No {TOKEN_ENV}. {TOKEN_HELP}")

    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(AGENT_HOME),
        "LANG": os.environ.get("LANG", "en_US.UTF-8"),
        "TERM": os.environ.get("TERM", "xterm-256color"),
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
        TOKEN_ENV: token,
        "DISABLE_AUTOUPDATER": "1",
    }
    if AGENT == "claude":
        env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
    return env


def parse_usage(data):
    """Parse usage from agent response, handling different formats."""
    if AGENT == "claude":
        usage = data.get("usage", {})
        return {
            "input_tokens": usage.get("input_tokens", 0)
            + usage.get("cache_creation_input_tokens", 0)
            + usage.get("cache_read_input_tokens", 0),
            "output_tokens": usage.get("output_tokens", 0),
            "cost_usd": data.get("total_cost_usd"),
        }
    else:  # opencode
        # opencode returns tokens in the last streaming event: tokens.input, tokens.output, tokens.reasoning, tokens.cache.read/write
        tokens = data.get("tokens", {})
        cache = tokens.get("cache", {})
        return {
            "input_tokens": tokens.get("input", 0) + cache.get("read", 0),
            "output_tokens": tokens.get("output", 0) + tokens.get("reasoning", 0),
            "cost_usd": data.get("cost"),
        }


def run_agent(prompt, session_id=None):
    """Run one turn. session_id=None starts a new session, otherwise resumes it."""

    AGENT_HOME.mkdir(parents=True, exist_ok=True)
    WORKSPACE.mkdir(exist_ok=True)

    if AGENT == "claude":
        command = [
            CMD,
            "-p",
            prompt,
            "--output-format",
            "json",
            *MODEL_FLAG,
            "--tools",
            TOOLS,
        ]
        if session_id:
            command += ["--resume", session_id]

        result = subprocess.run(
            command,
            cwd=WORKSPACE,
            capture_output=True,
            text=True,
            env=agent_env(),
            timeout=600,
        )

        if result.returncode != 0:
            raise RuntimeError(result.stderr or result.stdout)

        data = json.loads(result.stdout)
        usage_data = parse_usage(data)

        return {
            "text": data["result"],
            "session_id": data["session_id"],
            **usage_data,
        }

    else:  # opencode
        command = [
            CMD,
            "run",
            "--format",
            "json",
            *MODEL_FLAG,
        ]
        if session_id:
            command += ["--session", session_id]
        else:
            command += ["--archived"]
        command.append(prompt)

        result = subprocess.run(
            command,
            cwd=WORKSPACE,
            capture_output=True,
            text=True,
            env=agent_env(),
            timeout=600,
        )

        if result.returncode != 0:
            raise RuntimeError(result.stderr or result.stdout)

        # opencode outputs streaming JSON lines; parse the last valid one with sessionID/cost/tokens
        last_data = None
        for line in result.stdout.strip().split("\n"):
            line = line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
                if "sessionID" in parsed:
                    last_data = parsed
            except json.JSONDecodeError:
                continue

        if not last_data:
            raise RuntimeError("No valid JSON output from opencode")

        # Extract text from the text event
        text = ""
        for line in result.stdout.strip().split("\n"):
            line = line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
                if parsed.get("type") == "text" and parsed.get("part", {}).get("text"):
                    text = parsed["part"]["text"]
            except json.JSONDecodeError:
                continue

        # For opencode, cost and tokens are in the 'part' of the step_finish event
        part = last_data.get("part", {})
        usage_data = parse_usage(part)

        return {
            "text": text,
            "session_id": last_data["sessionID"],
            **usage_data,
        }


if __name__ == "__main__":
    print(run_agent(" ".join(sys.argv[1:]) or input("Enter your prompt> ")))