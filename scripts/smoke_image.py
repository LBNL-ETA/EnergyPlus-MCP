#!/usr/bin/env python3
"""Smoke-test a built EnergyPlus MCP image before it is published.

Usage: python scripts/smoke_image.py IMAGE [--platform linux/arm64]

1. EnergyPlus in the image runs a shipped example (design days only).
2. The server answers MCP over stdio: initialize, tools/list, and
   reference_docs status, which must report the expected EnergyPlus version
   with its documentation index available, model_upgrade can plan a sample
   model's upgrade to it, and (with --server-version) the server reports that
   version.

Standard library only, so it runs on a bare CI runner.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys

EXPECTED_TOOLS = {"simulation_manager", "model_preflight", "model_upgrade", "reference_docs", "hvac_manager"}


def docker_run(image: str, platform: str | None, *args: str, entrypoint: str | None = None) -> list[str]:
    command = ["docker", "run", "--rm", "-i"]
    if platform:
        command += ["--platform", platform]
    if entrypoint:
        command += ["--entrypoint", entrypoint]
    return command + [image, *args]


def check_energyplus(image: str, platform: str | None, version: str) -> None:
    script = (
        "set -e; energyplus --version; cd /tmp; "
        'energyplus -D -d out "$(dirname "$EPLUS_IDD_PATH")/ExampleFiles/1ZoneUncontrolled.idf" >/dev/null; '
        "tail -1 out/eplusout.err"
    )
    result = subprocess.run(
        docker_run(image, platform, "-c", script, entrypoint="sh"),
        capture_output=True, text=True, timeout=600,
    )
    print(result.stdout.strip())
    if result.returncode != 0:
        sys.exit(f"EnergyPlus check failed:\n{result.stderr}")
    if f"Version {version}" not in result.stdout:
        sys.exit(f"expected EnergyPlus {version}")
    if "Completed Successfully" not in result.stdout or " 0 Severe Errors" not in result.stdout:
        sys.exit("example simulation did not complete cleanly")


def tool_json(reply: dict, label: str) -> dict:
    result = reply.get("result") or {}
    if "error" in reply or result.get("isError"):
        sys.exit(f"{label} failed: {reply}")
    return json.loads(result["content"][0]["text"])


def check_mcp(image: str, platform: str | None, version: str, server_version: str | None) -> None:
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "smoke_image", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
            "name": "reference_docs", "arguments": {"action": "status"}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
            "name": "model_upgrade", "arguments": {
                "action": "plan", "idf_path": "sample_files/basic/5ZoneAirCooled.idf"}}},
    ]
    process = subprocess.Popen(
        docker_run(image, platform), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True,
    )
    replies: dict[int, dict] = {}
    try:
        for message in messages:
            process.stdin.write(json.dumps(message) + "\n")
            process.stdin.flush()
            if "id" not in message:
                continue
            while message["id"] not in replies:
                line = process.stdout.readline()
                if not line:
                    sys.exit(f"server exited early:\n{process.stderr.read()}")
                reply = json.loads(line)
                if "id" in reply:
                    replies[reply["id"]] = reply
    finally:
        process.stdin.close()
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()

    server = replies[1]["result"]["serverInfo"]
    tools = {tool["name"] for tool in replies[2]["result"]["tools"]}
    print(f"server {server.get('name')} {server.get('version')}: {len(tools)} tools")
    if server_version and server.get("version") != server_version:
        sys.exit(f"expected server version {server_version}")
    missing = EXPECTED_TOOLS - tools
    if missing:
        sys.exit(f"tools missing: {sorted(missing)}")
    status = tool_json(replies[3], "reference_docs status")
    print(f"reference_docs: available={status.get('available')} version={status.get('energyplus_version')}")
    if not status.get("available") or status.get("energyplus_version") != version:
        sys.exit(f"reference_docs is not ready for EnergyPlus {version}: {status}")
    plan = tool_json(replies[4], "model_upgrade plan")
    print(f"model_upgrade: {plan.get('source_version')} -> {plan.get('target_version')}, "
          f"{len(plan.get('steps', []))} steps, status={plan.get('status')}")
    if plan.get("status") != "ready" or plan.get("missing_assets"):
        sys.exit(f"model_upgrade cannot upgrade the sample model: {plan}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("image")
    parser.add_argument("--platform")
    parser.add_argument("--energyplus-version", default="26.2.0")
    parser.add_argument("--server-version", help="expected serverInfo.version, e.g. 0.3.0")
    args = parser.parse_args()
    check_energyplus(args.image, args.platform, args.energyplus_version)
    check_mcp(args.image, args.platform, args.energyplus_version, args.server_version)
    print("smoke test passed")


if __name__ == "__main__":
    main()
