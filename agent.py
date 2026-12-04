import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parent
AGENT_HOME = ROOT / "data" / "agent-home"
WORKSPACE = ROOT / "agent"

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
    TOOLS = "bash,read,edit,write,web_search,web_fetch,skill,tool_search,task"
    MODEL_FLAG = ["--model", "gpt-4o"]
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


token = os.environ.get(TOKEN_ENV) or read_env_file(".env", "envrc").get(TOKEN_ENV)
if not token:
    sys.exit(f"No {TOKEN_ENV}. {TOKEN_HELP}")

prompt = " ".join(sys.argv[1:]) or input("Enter your prompt> ")

AGENT_HOME.mkdir(parents=True, exist_ok=True)
WORKSPACE.mkdir(exist_ok=True)

env = {
    "PATH": os.environ["PATH"],
    "HOME": str(AGENT_HOME),
    "LANG": os.environ.get("LANG", "en_US.UTF-8"),
    "TERM": os.environ.get("TERM", "xterm-256color"),
    "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
    TOKEN_ENV: token,
    "DISABLE_AUTOUPDATER": "1",
}

result = subprocess.run(
    [
        CMD,
        "-p",
        prompt,
        "--output-format",
        "json",
        *MODEL_FLAG,
        "--tools",
        TOOLS,
    ],
    cwd=WORKSPACE,
    capture_output=True,
    text=True,
    env=env,
    timeout=300,
)

if result.returncode != 0:
    print(f"{CMD} failed:", result.stderr or result.stdout)
    sys.exit(1)

data = json.loads(result.stdout)
usage = data["usage"]

print("\nAgent: ", data["result"], "\n")
print(
    {
        "session_id": data["session_id"],
        "cost_usd": data["total_cost_usd"],
        "duration_ms": data["duration_ms"],
        "turns": data["num_turns"],
    }
)

print(
    {
        "input_tokens": usage["input_tokens"],
        "cache_write_tokens": usage["cache_creation_input_tokens"],
        "cache_read_tokens": usage["cache_read_input_tokens"],
        "output_tokens": usage["output_tokens"],
        "thinking_tokens": usage.get("output_tokens_details", {}).get(
            "thinking_tokens"
        ),
    }
)
