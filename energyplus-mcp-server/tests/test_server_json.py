"""server.json (the MCP Registry entry) stays in step with the package and image.

The registry accepts a version only if the image it names carries the
io.modelcontextprotocol.server.name label with the same server name, and
the publish workflow refuses a tag whose version differs from server.json.
"""

import json
import re
from pathlib import Path

from energyplus_mcp_server import __version__

REPO = Path(__file__).resolve().parents[2]
SERVER_JSON = json.loads((REPO / "server.json").read_text())


def test_server_json_version_matches_package():
    assert SERVER_JSON["version"] == __version__
    (package,) = SERVER_JSON["packages"]
    image, tag = package["identifier"].rsplit(":", 1)
    assert image == "ghcr.io/lbnl-eta/energyplus-mcp"
    assert tag == __version__


def test_dockerfile_label_matches_server_name():
    dockerfile = (REPO / "Dockerfile").read_text()
    labels = re.findall(r'io\.modelcontextprotocol\.server\.name="([^"]+)"', dockerfile)
    assert labels == [SERVER_JSON["name"]]


def test_description_fits_registry_limit():
    assert len(SERVER_JSON["description"]) <= 100
