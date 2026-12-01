#!/usr/bin/env python3
"""Export a Google-managed MCP (OneMCP) server's tools from Cloud API Registry
(cloudapiregistry.googleapis.com) into an Agent Registry `toolspec.json` file
and emit (or execute) the corresponding `gcloud agent-registry services create`
command.

Authentication uses Application Default Credentials (`google.auth.default()`)
with `AuthorizedSession`, which supports Certificate-Based Access (CBA/mTLS)
environments.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import Any

CLOUD_API_REGISTRY_BASE_URL = "https://cloudapiregistry.googleapis.com/v1"
CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"

# Agent Registry Service validation limits
MAX_CONTENT_SIZE_BYTES = 150 * 1024  # 150 KB
MAX_DISPLAY_NAME_LEN = 63
MAX_DESCRIPTION_LEN = 2048
SERVICE_ID_REGEX = re.compile(r"^[a-z][a-z0-9-]{2,61}[a-z0-9]$")

# Standard MCP ToolAnnotations fields
_TOOL_ANNOTATION_TYPES: dict[str, type] = {
    "title": str,
    "readOnlyHint": bool,
    "destructiveHint": bool,
    "idempotentHint": bool,
    "openWorldHint": bool,
}


def _create_authorized_session(project_id: str | None) -> tuple[Any, str]:
    """Creates a `google.auth` AuthorizedSession using ADC."""
    try:
        import google.auth
        from google.auth.transport.requests import AuthorizedSession
    except ImportError as exc:
        raise RuntimeError(
            "Missing dependency 'google-auth' (with requests transport). "
            "Install it with: pip install google-auth requests"
        ) from exc

    creds, adc_project = google.auth.default(
        scopes=[CLOUD_PLATFORM_SCOPE],
        quota_project_id=project_id,
    )
    resolved_project = (
        project_id
        or os.environ.get("GOOGLE_CLOUD_PROJECT")
        or os.environ.get("DEVSHELL_PROJECT_ID")
        or adc_project
    )
    if not resolved_project:
        raise RuntimeError(
            "Could not determine GCP project. Pass --project=PROJECT_ID or set GOOGLE_CLOUD_PROJECT."
        )
    if project_id is None and hasattr(creds, "with_quota_project"):
        creds = creds.with_quota_project(resolved_project)
    return AuthorizedSession(creds), resolved_project


def list_mcp_servers(
    session: Any,
    project_id: str,
    location: str = "global",
    base_url: str = CLOUD_API_REGISTRY_BASE_URL,
) -> list[dict[str, Any]]:
    """Lists all McpServer resources from cloudapiregistry.googleapis.com."""
    url = f"{base_url}/projects/{project_id}/locations/{location}/mcpServers"
    servers: list[dict[str, Any]] = []
    page_token: str | None = None

    while True:
        params: dict[str, Any] = {"pageSize": 100}
        if page_token:
            params["pageToken"] = page_token
        resp = session.get(url, params=params)
        resp.raise_for_status()
        payload = resp.json()
        servers.extend(payload.get("mcpServers", []))
        page_token = payload.get("nextPageToken")
        if not page_token:
            break

    return servers


def get_mcp_server(
    session: Any,
    server_resource_name: str,
    base_url: str = CLOUD_API_REGISTRY_BASE_URL,
) -> dict[str, Any]:
    """Gets a single McpServer resource by full resource name."""
    encoded_name = urllib.parse.quote(server_resource_name, safe="/")
    url = f"{base_url}/{encoded_name}"
    resp = session.get(url)
    resp.raise_for_status()
    return resp.json()


def resolve_mcp_server(
    session: Any,
    project_id: str,
    server_query: str,
    location: str = "global",
    base_url: str = CLOUD_API_REGISTRY_BASE_URL,
) -> dict[str, Any]:
    """Resolves a server query (full resource name, server ID, or substring) to an McpServer."""
    if server_query.startswith("projects/") and "/mcpServers/" in server_query:
        return get_mcp_server(session, server_query, base_url=base_url)

    servers = list_mcp_servers(session, project_id, location=location, base_url=base_url)
    if not servers:
        raise LookupError(
            f"No MCP servers found in projects/{project_id}/locations/{location}. "
            "Ensure cloudapiregistry.googleapis.com and the target MCP server are enabled."
        )

    query_lower = server_query.strip().lower()

    # 1. Exact server ID match (last path segment)
    exact_id = [
        s for s in servers if s.get("name", "").rsplit("/", 1)[-1].lower() == query_lower
    ]
    if len(exact_id) == 1:
        return exact_id[0]

    # 2. Exact Google 1P shorthand match (e.g. "bigquery" -> "google:bigquery.googleapis.com:mcp")
    shorthand_candidates = {
        f"google:{query_lower}.googleapis.com:mcp",
        f"google:{query_lower}:mcp",
    }
    shorthand_matches = [
        s
        for s in servers
        if s.get("name", "").rsplit("/", 1)[-1].lower() in shorthand_candidates
    ]
    if len(shorthand_matches) == 1:
        return shorthand_matches[0]

    # 3. Substring match across resource name, displayName, and urls
    matches = []
    for s in servers:
        haystack = " ".join(
            [
                s.get("name", ""),
                s.get("displayName", ""),
                " ".join(s.get("urls", [])),
            ]
        ).lower()
        if query_lower in haystack:
            matches.append(s)

    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        names = "\n  - ".join(s.get("name", "<unknown>") for s in matches)
        raise LookupError(
            f"Multiple MCP servers matched '{server_query}'. Pass a more specific server ID:\n  - {names}"
        )

    available = "\n  - ".join(s.get("name", "<unknown>") for s in servers)
    raise LookupError(
        f"No MCP server matched '{server_query}'. Available servers:\n  - {available}"
    )


def list_mcp_tools(
    session: Any,
    server_resource_name: str,
    base_url: str = CLOUD_API_REGISTRY_BASE_URL,
) -> list[dict[str, Any]]:
    """Lists all McpTool resources under the given McpServer resource name."""
    encoded_name = urllib.parse.quote(server_resource_name, safe="/")
    url = f"{base_url}/{encoded_name}/mcpTools"
    tools: list[dict[str, Any]] = []
    page_token: str | None = None

    while True:
        params: dict[str, Any] = {"pageSize": 100}
        if page_token:
            params["pageToken"] = page_token
        resp = session.get(url, params=params)
        resp.raise_for_status()
        payload = resp.json()
        tools.extend(payload.get("mcpTools", []))
        page_token = payload.get("nextPageToken")
        if not page_token:
            break

    return tools


def _normalize_schema(schema: Any, *, require_object: bool = True) -> dict[str, Any] | None:
    """Normalizes a JSON Schema object so it conforms to McpToolSpec.schema.json."""
    if not isinstance(schema, dict) or not schema:
        return {"type": "object", "properties": {}} if require_object else None

    normalized = dict(schema)
    schema_type = normalized.get("type")
    if schema_type is None:
        if require_object:
            normalized["type"] = "object"
        else:
            return None
    elif schema_type != "object":
        if require_object:
            normalized["type"] = "object"
        else:
            return None

    return normalized


def _normalize_annotations(raw_annotations: Any) -> dict[str, Any]:
    """Filters annotations to the 5 standard MCP ToolAnnotations fields with valid types."""
    if not isinstance(raw_annotations, dict):
        return {}

    cleaned: dict[str, Any] = {}
    for key, expected_type in _TOOL_ANNOTATION_TYPES.items():
        if key not in raw_annotations:
            continue
        val = raw_annotations[key]
        # Note: in Python isinstance(True, int) is True, so check bool explicitly.
        if expected_type is bool:
            if isinstance(val, bool):
                cleaned[key] = val
        elif isinstance(val, expected_type) and val != "":
            cleaned[key] = val
    return cleaned


def convert_mcp_tool(raw_tool: dict[str, Any]) -> dict[str, Any]:
    """Converts a Cloud API Registry McpTool dict into an Agent Registry McpToolSpec Tool."""
    raw_name = raw_tool.get("name", "")
    tool_name = raw_name.rsplit("/", 1)[-1].strip()
    if not tool_name:
        raise ValueError(f"McpTool is missing a valid 'name': {raw_tool!r}")

    tool: dict[str, Any] = {
        "name": tool_name,
        "inputSchema": _normalize_schema(raw_tool.get("inputSchema"), require_object=True),
    }

    display_name = raw_tool.get("displayName")
    if isinstance(display_name, str) and display_name.strip():
        tool["title"] = display_name.strip()

    description = raw_tool.get("description")
    if isinstance(description, str) and description.strip():
        tool["description"] = description.strip()

    output_schema = _normalize_schema(raw_tool.get("outputSchema"), require_object=False)
    if output_schema is not None:
        tool["outputSchema"] = output_schema

    annotations = _normalize_annotations(raw_tool.get("annotations"))
    if annotations:
        tool["annotations"] = annotations

    meta = raw_tool.get("_meta")
    if isinstance(meta, dict) and meta:
        tool["_meta"] = meta

    return tool


def build_tool_spec(
    raw_tools: list[dict[str, Any]],
    *,
    include_tools: set[str] | None = None,
    exclude_tools: set[str] | None = None,
) -> dict[str, Any]:
    """Builds an Agent Registry `McpToolSpec` document (`{"tools": [...]}`)."""
    converted: list[dict[str, Any]] = []
    for raw in raw_tools:
        tool = convert_mcp_tool(raw)
        name = tool["name"]
        if include_tools and name not in include_tools:
            continue
        if exclude_tools and name in exclude_tools:
            continue
        converted.append(tool)

    return {"tools": converted}


def normalize_server_urls(urls: list[str]) -> list[str]:
    """Ensures every MCP server URL includes an explicit https:// (or http://) scheme."""
    normalized: list[str] = []
    for raw_url in urls:
        u = raw_url.strip()
        if not u:
            continue
        if not re.match(r"^https?://", u, re.IGNORECASE):
            u = f"https://{u}"
        if u not in normalized:
            normalized.append(u)
    return normalized


def derive_service_id(server_resource_name: str) -> str:
    """Derives a valid Agent Registry Service ID (4-63 chars, ^[a-z][a-z0-9-]{2,61}[a-z0-9]$)."""
    raw_id = server_resource_name.rsplit("/", 1)[-1].lower()
    raw_id = re.sub(r"^google:", "", raw_id)
    raw_id = raw_id.replace(".googleapis.com", "")
    slug = re.sub(r"[^a-z0-9]+", "-", raw_id).strip("-")
    if not slug or not slug[0].isalpha():
        slug = f"mcp-{slug}" if slug else "mcp-server"
    if len(slug) < 4:
        slug = f"{slug}-mcp"
    slug = slug[:63].rstrip("-")
    if len(slug) < 4:
        slug = f"{slug}0000"[:4]
    return slug


def validate_service_id(service_id: str) -> str:
    """Validates an Agent Registry Service ID against server constraints."""
    if not SERVICE_ID_REGEX.match(service_id):
        raise ValueError(
            f"Invalid --service-id '{service_id}'. "
            "Must be 4-63 characters matching ^[a-z][a-z0-9-]{2,61}[a-z0-9]$ "
            "(lowercase letters, digits, hyphens; must start with a letter and end with alphanumeric)."
        )
    return service_id


def truncate_text(value: str | None, max_len: int) -> str | None:
    """Truncates optional text cleanly to Agent Registry field length limits."""
    if not value:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 3].rstrip() + "..."


def build_gcloud_command(
    *,
    action: str,
    service_id: str,
    project_id: str,
    location: str,
    spec_path: str,
    urls: list[str],
    display_name: str | None = None,
    description: str | None = None,
    protocol_binding: str = "jsonrpc",
) -> list[str]:
    """Constructs the `gcloud agent-registry services {create|update}` argv list."""
    cmd = [
        "gcloud",
        "agent-registry",
        "services",
        action,
        service_id,
        f"--project={project_id}",
        f"--location={location}",
    ]
    if display_name:
        cmd.append(f"--display-name={display_name}")
    if description:
        cmd.append(f"--description={description}")

    if action == "create":
        cmd.append("--mcp-server-spec-type=tool-spec")
    cmd.append(f"--mcp-server-spec-content={spec_path}")

    for url in urls:
        cmd.append(f"--interfaces=url={url},protocolBinding={protocol_binding}")

    return cmd


def format_shell_command(argv: list[str]) -> str:
    """Formats an argv list as a readable multi-line shell command."""
    if len(argv) <= 5:
        return " ".join(shlex.quote(a) for a in argv)
    head = " ".join(shlex.quote(a) for a in argv[:5])
    flags = " \\\n  ".join(shlex.quote(a) for a in argv[5:])
    return f"{head} \\\n  {flags}"


def _parse_csv_set(raw: str | None) -> set[str] | None:
    if not raw:
        return None
    items = {part.strip() for part in raw.split(",") if part.strip()}
    return items or None


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Export a Google-managed MCP (OneMCP) server's tool specification from "
            "cloudapiregistry.googleapis.com into a toolspec.json file ready for "
            "`gcloud agent-registry services create`."
        )
    )
    parser.add_argument(
        "--server",
        "-s",
        help=(
            "MCP server name, ID, or substring in Cloud API Registry "
            "(e.g., 'bigquery', 'bigquery.googleapis.com', or full resource name)."
        ),
    )
    parser.add_argument(
        "--list-servers",
        action="store_true",
        help="List available MCP servers from cloudapiregistry.googleapis.com and exit.",
    )
    parser.add_argument(
        "--project",
        "-p",
        help="Source GCP project ID for cloudapiregistry.googleapis.com (defaults to ADC/GOOGLE_CLOUD_PROJECT).",
    )
    parser.add_argument(
        "--registry-location",
        default="global",
        help="Cloud API Registry location to query (default: global).",
    )
    parser.add_argument(
        "--target-project",
        help="Target GCP project ID for Agent Registry service registration (defaults to --project).",
    )
    parser.add_argument(
        "--target-location",
        default="global",
        help="Target Agent Registry location for services create/update (default: global).",
    )
    parser.add_argument(
        "--service-id",
        help="Service ID for Agent Registry (4-63 lowercase alphanumeric/hyphen chars; auto-derived if omitted).",
    )
    parser.add_argument(
        "--display-name",
        help="Override display name for Agent Registry service (max 63 chars).",
    )
    parser.add_argument(
        "--description",
        help="Override description for Agent Registry service (max 2048 chars).",
    )
    parser.add_argument(
        "--url",
        action="append",
        dest="urls",
        help="Override MCP endpoint URL (repeatable; defaults to server.urls from Cloud API Registry).",
    )
    parser.add_argument(
        "--include-tools",
        help="Optional comma-separated allowlist of tool names to include.",
    )
    parser.add_argument(
        "--exclude-tools",
        help="Optional comma-separated denylist of tool names to exclude.",
    )
    parser.add_argument(
        "--output",
        "-o",
        help="Output path for toolspec.json (default: '<service-id>-toolspec.json'; use '-' for stdout).",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="Write minified JSON to reduce payload size (Agent Registry limit is 150 KB).",
    )
    parser.add_argument(
        "--action",
        choices=["create", "update"],
        default="create",
        help="Agent Registry gcloud action to emit/run (default: create).",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Execute the generated `gcloud agent-registry services` command after writing toolspec.json.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if not args.list_servers and not args.server:
        print("Error: pass --server <name> (e.g., --server bigquery) or --list-servers.", file=sys.stderr)
        return 2

    try:
        session, source_project = _create_authorized_session(args.project)
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.list_servers:
        servers = list_mcp_servers(session, source_project, location=args.registry_location)
        if not servers:
            print(f"No MCP servers found in projects/{source_project}/locations/{args.registry_location}.")
            return 0
        for s in servers:
            urls = ", ".join(normalize_server_urls(s.get("urls", [])))
            print(f"{s.get('name')}  [{s.get('displayName', '')}]  {urls}")
        return 0

    try:
        server = resolve_mcp_server(
            session,
            source_project,
            args.server,
            location=args.registry_location,
        )
    except LookupError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    server_name = server["name"]
    raw_tools = list_mcp_tools(session, server_name)
    tool_spec = build_tool_spec(
        raw_tools,
        include_tools=_parse_csv_set(args.include_tools),
        exclude_tools=_parse_csv_set(args.exclude_tools),
    )

    if not tool_spec["tools"]:
        print(
            f"Warning: 0 tools matched for '{server_name}' (raw tool count: {len(raw_tools)}).",
            file=sys.stderr,
        )

    service_id = validate_service_id(args.service_id or derive_service_id(server_name))
    target_project = args.target_project or source_project
    urls = normalize_server_urls(args.urls or server.get("urls", []))
    if not urls:
        print(
            "Error: No MCP server URLs found on the server resource. Pass --url https://...",
            file=sys.stderr,
        )
        return 1

    display_name = truncate_text(
        args.display_name or server.get("displayName") or service_id,
        MAX_DISPLAY_NAME_LEN,
    )
    description = truncate_text(
        args.description if args.description is not None else server.get("description"),
        MAX_DESCRIPTION_LEN,
    )

    serialized = (
        json.dumps(tool_spec, separators=(",", ":"))
        if args.compact
        else json.dumps(tool_spec, indent=2) + "\n"
    )
    size_bytes = len(serialized.encode("utf-8"))
    if size_bytes > MAX_CONTENT_SIZE_BYTES:
        print(
            f"Warning: toolspec size is {size_bytes:,} bytes, exceeding Agent Registry's "
            f"{MAX_CONTENT_SIZE_BYTES:,}-byte (150 KB) limit. "
            "Try --compact or filter tools with --include-tools / --exclude-tools.",
            file=sys.stderr,
        )

    if args.output == "-":
        if args.execute:
            print("Error: --execute cannot be combined with --output - (stdout).", file=sys.stderr)
            return 2
        sys.stdout.write(serialized)
        spec_path = f"{service_id}-toolspec.json"
        info_stream = sys.stderr
    else:
        output_path = Path(args.output or f"{service_id}-toolspec.json")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(serialized, encoding="utf-8")
        spec_path = str(output_path)
        info_stream = sys.stdout
        print(
            f"Wrote {len(tool_spec['tools'])} tool(s) ({size_bytes:,} bytes) from {server_name} to {spec_path}",
            file=info_stream,
        )

    gcloud_cmd = build_gcloud_command(
        action=args.action,
        service_id=service_id,
        project_id=target_project,
        location=args.target_location,
        spec_path=spec_path,
        urls=urls,
        display_name=display_name,
        description=description,
    )

    print("\nRegister in Agent Registry with:\n", file=info_stream)
    print(format_shell_command(gcloud_cmd), file=info_stream)

    if args.execute:
        print("\nExecuting gcloud command...", file=sys.stderr)
        completed = subprocess.run(gcloud_cmd, check=False)
        return completed.returncode

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
