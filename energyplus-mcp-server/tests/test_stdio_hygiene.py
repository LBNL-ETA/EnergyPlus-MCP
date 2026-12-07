"""Over stdio, stdout carries only MCP JSON-RPC messages.

pydot3k, imported through eppy's loopdiagram, prints a notice to stdout when
its optional dot_parser is missing. That line arrived before the reply to
initialize and broke strict MCP clients.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from energyplus_mcp_server import __version__

SERVER_DIR = Path(__file__).resolve().parents[1]
REAL_IDD = os.getenv("EPLUS_IDD_PATH", "/app/software/EnergyPlusV26-2-0/Energy+.idd")


@pytest.mark.skipif(not os.path.exists(REAL_IDD), reason="the server needs an EnergyPlus IDD to start")
def test_stdio_stdout_is_only_json_rpc_and_reports_package_version(tmp_path):
    env = {k: v for k, v in os.environ.items() if k not in ("MCP_TRANSPORT", "MCP_TOKENS")}
    env["WORKSPACE_ROOT"] = str(tmp_path)
    # Unbuffered, as in Docker images: a stray print then lands before the
    # first reply instead of sitting in a buffer.
    env["PYTHONUNBUFFERED"] = "1"
    initialize = {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                   "clientInfo": {"name": "test", "version": "1"}},
    }
    result = subprocess.run(
        [sys.executable, "-m", "energyplus_mcp_server.server"],
        input=json.dumps(initialize) + "\n", capture_output=True, text=True,
        cwd=SERVER_DIR, env=env, timeout=120,
    )
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert lines, result.stderr[-2000:]
    replies = [json.loads(line) for line in lines]  # any stray text fails here
    assert all(reply.get("jsonrpc") == "2.0" for reply in replies)
    server_info = replies[0]["result"]["serverInfo"]
    assert server_info["version"] == __version__
