# FlashLine MCP server

Lets Claude (Claude Desktop, Claude Code, or any MCP client) answer questions about your robot
fleet and plan releases, using the same tracker the station uses.

**Safety:** the MCP server never touches hardware and never bypasses a gate. Reading is free;
anything that changes data needs `confirm=true`; `start_release` is a dry run that only
writes a plan file for the station operator.

## 1. Prerequisites

Follow the main [README](../README.md) first (virtual environment + `pip install -e ".[dev]"`).
`explain_failure` additionally needs `ANTHROPIC_API_KEY` in the environment of the MCP server
(see "API key" below). Everything else works without it.

## 2. Check it starts

```bash
# from the repo root
python -m flashline.mcp_server --config config/demo.yaml
```

It prints nothing and waits for an MCP client on stdin/stdout (press Ctrl+C to quit).

## 3. Add it to Claude Code

Use the Python inside the project's virtual environment and **absolute paths**:

```bash
# Windows
claude mcp add flashline -- C:\path\to\FlashLine\.venv\Scripts\python.exe -m flashline.mcp_server --config C:\path\to\FlashLine\config\demo.yaml

# macOS / Linux
claude mcp add flashline -- /path/to/FlashLine/.venv/bin/python -m flashline.mcp_server --config /path/to/FlashLine/config/demo.yaml
```

Run `claude mcp list` to confirm it shows as connected.

## 4. Add it to Claude Desktop

Edit `claude_desktop_config.json` (Claude Desktop > Settings > Developer > Edit Config), then restart Claude Desktop:

```json
{
  "mcpServers": {
    "flashline": {
      "command": "C:\\path\\to\\FlashLine\\.venv\\Scripts\\python.exe",
      "args": ["-m", "flashline.mcp_server", "--config", "C:\\path\\to\\FlashLine\\config\\demo.yaml"],
      "cwd": "C:\\path\\to\\FlashLine"
    }
  }
}
```

No key goes in this file: store it once with `python -m flashline key set` (see the README) and the server finds it. Never commit a file that contains a real key.

## API key

`explain_failure` calls Claude through the debugger agent (read-only: it explains, it never patches).
The key is read from the OS credential store (`python -m flashline key set`) or the `ANTHROPIC_API_KEY` environment variable. Without a key the tool
still works, but returns the raw failure summary and a note instead of an AI diagnosis.

## Tools

| Tool | What it does |
|---|---|
| `list_robots(filter="")` | All robots; `filter` is matched case-insensitively against every column |
| `get_robot_by_mac(mac)` | One robot by MAC (any format: `aa-bb-cc-dd-ee-ff`, `AABBCCDDEEFF`, ...) |
| `list_outdated(latest_version="")` | Robots behind the latest version (default: `firmware_demo/version.txt`) |
| `get_flash_history(robot_number)` | Every flash attempt for a robot |
| `integrity_report()` | Duplicate MACs / robot numbers in the tracker |
| `register_robot(mac, confirm=false)` | Dry run by default; with `confirm=true` reserves a robot number (the record is only committed when the board is flashed at the station) |
| `start_release(target_version, robots=None, confirm=false)` | **Dry run only**: who would be upgraded / skipped / blocked. `confirm=true` just saves a plan JSON in `runtime/releases/` |
| `explain_failure(run_id)` | Reads `runtime/journal/<run_id>.jsonl` + flash events and explains a failed run (needs the API key) |

## Example questions

* "Which robots are behind?"
* "Show me every robot with status failed_flash."
* "What firmware is the board with MAC DE:AD:BE:EF:00:04 running?"
* "Show the flash history of robot 19."
* "Is there anything wrong with the tracker data?" (integrity report)
* "If I released 1.3.0 today, which robots would be upgraded, skipped or blocked?"
* "Would a board with MAC AA:BB:CC:00:11:22 be a new robot? Reserve a number for it."
* "Why did run R20261220-101500-ab12 fail?"

## Using your own dataset

The server reads whatever the config points at (`tracker.csv.data_dir`), so if you change the dataset or add columns to
`robots.csv` as described in the README, Claude sees the new columns automatically.
