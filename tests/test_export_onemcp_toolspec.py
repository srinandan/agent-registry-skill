"""Offline unit tests for agent-registry/scripts/export_onemcp_toolspec.py."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "agent-registry" / "scripts" / "export_onemcp_toolspec.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("export_onemcp_toolspec", SCRIPT_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mod = _load_module()


class _FakeResponse:
    def __init__(self, payload: dict[str, Any], status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> dict[str, Any]:
        return self._payload


class _FakeSession:
    def __init__(self, routes: dict[tuple[str, str | None], dict[str, Any]]):
        self._routes = routes
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    def get(self, url: str, params: dict[str, Any] | None = None) -> _FakeResponse:
        self.calls.append((url, params))
        page_token = (params or {}).get("pageToken")
        key = (url, page_token)
        if key not in self._routes:
            raise AssertionError(f"Unexpected GET {key}; available={list(self._routes)}")
        return _FakeResponse(self._routes[key])


def test_convert_mcp_tool_normalizes_fields():
    raw = {
        "name": "projects/123/locations/global/mcpServers/google:bigquery.googleapis.com:mcp/mcpTools/execute_sql",
        "displayName": "Execute SQL",
        "description": "Runs a GoogleSQL query.",
        "inputSchema": {
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
        "outputSchema": {
            "type": "object",
            "properties": {"rows": {"type": "array"}},
        },
        "annotations": {
            "title": "Execute SQL",
            "readOnlyHint": False,
            "destructiveHint": True,
            "unknownCustomKey": "should-be-dropped",
            "idempotentHint": "not-a-bool",
        },
    }

    converted = mod.convert_mcp_tool(raw)
    assert converted == {
        "name": "execute_sql",
        "title": "Execute SQL",
        "description": "Runs a GoogleSQL query.",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
        "outputSchema": {
            "type": "object",
            "properties": {"rows": {"type": "array"}},
        },
        "annotations": {
            "title": "Execute SQL",
            "readOnlyHint": False,
            "destructiveHint": True,
        },
    }


def test_convert_mcp_tool_handles_missing_input_schema_and_non_object_output_schema():
    raw = {
        "name": "projects/p/locations/global/mcpServers/s/mcpTools/list_dataset_ids",
        "outputSchema": {"type": "array"},
    }
    converted = mod.convert_mcp_tool(raw)
    assert converted["name"] == "list_dataset_ids"
    assert converted["inputSchema"] == {"type": "object", "properties": {}}
    assert "outputSchema" not in converted
    assert "annotations" not in converted


def test_normalize_server_urls_adds_https_scheme():
    urls = mod.normalize_server_urls(
        [
            "bigquery.googleapis.com/mcp",
            "https://bigquery.googleapis.com/mcp",
            "http://localhost:8080/mcp",
            "  ",
        ]
    )
    assert urls == [
        "https://bigquery.googleapis.com/mcp",
        "http://localhost:8080/mcp",
    ]


@pytest.mark.parametrize(
    ("resource_name", "expected"),
    [
        (
            "projects/123/locations/global/mcpServers/google:bigquery.googleapis.com:mcp",
            "bigquery-mcp",
        ),
        (
            "projects/123/locations/global/mcpServers/google:logging.googleapis.com:mcp",
            "logging-mcp",
        ),
        (
            "projects/123/locations/us-central1/mcpServers/apphub:my_tool",
            "apphub-my-tool",
        ),
    ],
)
def test_derive_service_id_matches_regex(resource_name: str, expected: str):
    service_id = mod.derive_service_id(resource_name)
    assert service_id == expected
    assert mod.validate_service_id(service_id) == expected


def test_validate_service_id_rejects_invalid():
    with pytest.raises(ValueError):
        mod.validate_service_id("BQ_Invalid")
    with pytest.raises(ValueError):
        mod.validate_service_id("ab")


def test_resolve_and_paginate_end_to_end(tmp_path: Path, monkeypatch, capsys):
    base = mod.CLOUD_API_REGISTRY_BASE_URL
    servers_url = f"{base}/projects/demo-proj/locations/global/mcpServers"
    bq_name = "projects/demo-proj/locations/global/mcpServers/google:bigquery.googleapis.com:mcp"
    bq_tools_url = (
        f"{base}/projects/demo-proj/locations/global/mcpServers/"
        "google%3Abigquery.googleapis.com%3Amcp/mcpTools"
    )

    fake_session = _FakeSession(
        {
            (servers_url, None): {
                "mcpServers": [
                    {
                        "name": bq_name,
                        "displayName": "BigQuery MCP Server",
                        "description": "Google-managed BigQuery MCP server.",
                        "urls": ["bigquery.googleapis.com/mcp"],
                    }
                ]
            },
            (bq_tools_url, None): {
                "mcpTools": [
                    {
                        "name": f"{bq_name}/mcpTools/list_dataset_ids",
                        "description": "List datasets.",
                        "inputSchema": {"type": "object", "properties": {}},
                        "annotations": {"readOnlyHint": True},
                    }
                ],
                "nextPageToken": "page-2",
            },
            (bq_tools_url, "page-2"): {
                "mcpTools": [
                    {
                        "name": f"{bq_name}/mcpTools/execute_sql",
                        "description": "Run SQL.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"query": {"type": "string"}},
                            "required": ["query"],
                        },
                    }
                ]
            },
        }
    )

    monkeypatch.setattr(
        mod,
        "_create_authorized_session",
        lambda project_id: (fake_session, project_id or "demo-proj"),
    )

    out_file = tmp_path / "bq-toolspec.json"
    rc = mod.main(
        [
            "--server=bigquery",
            "--project=demo-proj",
            "--target-location=us-central1",
            f"--output={out_file}",
        ]
    )
    assert rc == 0

    spec = json.loads(out_file.read_text(encoding="utf-8"))
    assert [t["name"] for t in spec["tools"]] == ["list_dataset_ids", "execute_sql"]
    assert spec["tools"][0]["annotations"] == {"readOnlyHint": True}

    stdout = capsys.readouterr().out
    assert "gcloud agent-registry services create bigquery-mcp" in stdout
    assert "--project=demo-proj" in stdout
    assert "--location=us-central1" in stdout
    assert "--mcp-server-spec-type=tool-spec" in stdout
    assert f"--mcp-server-spec-content={out_file}" in stdout
    assert "--interfaces=url=https://bigquery.googleapis.com/mcp,protocolBinding=jsonrpc" in stdout


def test_include_and_exclude_tools_filtering():
    raw_tools = [
        {"name": "projects/p/locations/global/mcpServers/s/mcpTools/list_dataset_ids"},
        {"name": "projects/p/locations/global/mcpServers/s/mcpTools/execute_sql"},
        {"name": "projects/p/locations/global/mcpServers/s/mcpTools/execute_sql_readonly"},
    ]
    spec = mod.build_tool_spec(
        raw_tools,
        include_tools={"list_dataset_ids", "execute_sql_readonly"},
        exclude_tools={"list_dataset_ids"},
    )
    assert [t["name"] for t in spec["tools"]] == ["execute_sql_readonly"]
