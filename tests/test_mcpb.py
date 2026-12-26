"""The Claude Desktop bundle manifest agrees with the package it is built from."""
import json
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_the_bundle_manifest_matches_the_package():
    manifest = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert manifest["version"] == project["version"]
    assert manifest["compatibility"]["runtimes"]["python"] == project["requires-python"]
    entry = manifest["server"]["entry_point"]
    assert (ROOT / entry).is_file() and entry in manifest["server"]["mcp_config"]["args"]
