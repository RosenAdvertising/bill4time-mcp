"""Exercise the published billing workflows against synthetic Bill4Time responses."""

import ast
import asyncio
import json
import logging
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp import MCPError
from mcp_types import CallToolResult, GetPromptResult, InputRequiredResult, TextContent
from test_list_contracts import _client_with_stub_session
from test_spec_2026_07_28 import _post_modern

from bill4time_mcp import server

README = Path(__file__).resolve().parents[1] / "README.md"
DATES = {"start_date": "2026-02-01", "end_date": "2026-02-28"}
ACCOUNT = {"client_id": "42"}


def test_every_registered_tool_makes_one_get(monkeypatch, tool_samples):
    client, session = _client_with_stub_session()
    monkeypatch.setattr(server, "_client", client)

    async def exercise_tools():
        assert len(tool_samples) == 59
        for name, args in tool_samples.items():
            before = len(session.calls)
            result = await server.mcp.call_tool(name, args)
            assert isinstance(result, CallToolResult), name
            assert not result.is_error, name
            assert len(session.calls) == before + 1, name

    asyncio.run(exercise_tools())


def test_read_only_discovery_and_list_descriptions():
    tools = asyncio.run(server.mcp.list_tools())
    assert len(tools) == 59
    for tool in tools:
        assert tool.annotations is not None, tool.name
        assert tool.annotations.model_dump(by_alias=True, exclude_unset=True) == {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        }
        if tool.name.startswith("list_"):
            assert tool.description, tool.name
            description = tool.description.lower()
            assert "list all" not in description
            assert "up to `top`" in description and "max 200" in description
            if "skip" in tool.input_schema["properties"]:
                assert "page with skip" in description
            else:
                assert "no skip" in description
                assert (
                    "alphabetical" if tool.name == "list_open_projects" else "newest"
                ) in description

    instructions = server.mcp.instructions
    assert instructions and len(instructions) <= 3500
    lead = instructions.split("\n\n")[0]
    assert len(lead) <= 512
    assert "59 read-only tools, 0 writes, 0 deletes" in lead
    assert "Never report a partial trust ledger as a trust balance" in lead


@pytest.mark.parametrize(
    ("prompt", "arguments", "lists"),
    [
        ("unbilled_time_report", DATES, {"list_time_entries"}),
        (
            "client_billing_summary",
            ACCOUNT,
            {"list_projects", "list_time_entries", "list_invoices", "list_payments"},
        ),
        ("trust_account_review", ACCOUNT, {"list_trust_records", "list_invoices"}),
    ],
)
def test_workflows_page_the_rendered_calls(monkeypatch, prompt, arguments, lists):
    """Run the prompt's named list calls, including a final empty or short page."""
    client, session = _client_with_stub_session()
    monkeypatch.setattr(server, "_client", client)
    offsets = {}
    expected_filter = (
        "entryDate ge '2026-02-01' AND entryDate le '2026-02-28'"
        if prompt == "unbilled_time_report"
        else "clientId eq 42"
    )

    def get(url, params, **kwargs):
        resource = url.rsplit("/", 1)[-1]
        assert params["$filter"] == expected_filter
        assert params["$orderby"] == "id asc"
        assert params["$top"] == 200
        skip = params.get("$skip", 0)
        offsets.setdefault(resource, []).append(skip)
        # Exact multiples require an extra read to prove completion.
        size = 400 if resource == "invoices" else 437
        rows = [{"id": i, "amount": 2} for i in range(skip, min(skip + 200, size))]
        return SimpleNamespace(ok=True, status_code=200, json=lambda: rows)

    monkeypatch.setattr(session, "get", get)
    result = asyncio.run(server.mcp.get_prompt(prompt, arguments))
    assert isinstance(result, GetPromptResult)
    content = result.messages[0].content
    assert isinstance(content, TextContent)
    text = content.text
    assert re.findall(r"^## (.+)$", text, re.M) == [
        "Goal",
        "Steps",
        "Coverage",
        "Output",
        "Limits",
    ]
    coverage, output = text.split("## Coverage")[1].split("## Output")
    assert "skip=0, 200, 400" in coverage and "until a short page" in coverage
    assert "partial" in coverage and "withhold" in coverage
    assert "exact row count" in output and "whether pagination completed" in output
    assert set(re.findall(r"\blist_\w+", text)) == lists
    if prompt == "trust_account_review":
        assert (
            "A balance computed from a partial list must not be reported as the trust balance; "
            "this is a ledger review, not a three-way reconciliation."
        ) in text

    calls = re.findall(r"`(list_\w+\(.*?\))`", text)
    assert len(calls) == len(lists)
    for source in calls:
        call = ast.parse(source, mode="eval").body
        assert isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
        name = call.func.id
        args = {}
        for kw in call.keywords:
            assert kw.arg is not None
            args[kw.arg] = ast.literal_eval(kw.value)
        assert args == {
            "filter_expr": expected_filter,
            "top": 200,
            "skip": 0,
            "orderby": "id asc",
        }
        rows = []
        for _ in range(3):
            page = asyncio.run(server.mcp.call_tool(name, args))
            assert isinstance(page, CallToolResult) and not page.is_error
            assert isinstance(page.content[0], TextContent)
            batch = json.loads(page.content[0].text)
            rows.extend(batch)
            if len(batch) < args["top"]:
                break
            args["skip"] += args["top"]
        else:
            pytest.fail("The list never returned a short page")
        size = 400 if name == "list_invoices" else 437
        assert [row["id"] for row in rows] == list(range(size))
        assert sum(row["amount"] for row in rows) == 2 * size
    assert len(offsets) == len(lists)
    assert all(skips == [0, 200, 400] for skips in offsets.values())


@pytest.mark.parametrize(
    ("uri", "heading"),
    [
        ("bill4time://active_clients", "First 50 active clients"),
        ("bill4time://users", "First 50 users"),
    ],
)
def test_live_resources_disclose_and_enforce_caps(monkeypatch, uri, heading):
    client, session = _client_with_stub_session()
    monkeypatch.setattr(server, "_client", client)
    params_seen = []

    def overfilled(url, params, **kwargs):
        params_seen.append(params)
        return SimpleNamespace(
            ok=True, status_code=200, json=lambda: [{"id": i} for i in range(55)]
        )

    monkeypatch.setattr(session, "get", overfilled)
    resources = asyncio.run(server.mcp.list_resources())
    resource = next(item for item in resources if str(item.uri) == uri)
    assert resource.title == heading
    assert resource.description and resource.description.startswith(heading)
    contents = asyncio.run(server.mcp.read_resource(uri))
    assert not isinstance(contents, InputRequiredResult)
    (item,) = contents
    assert len(json.loads(item.content)) == 50
    assert params_seen[0]["$top"] == 50
    if uri.endswith("active_clients"):
        assert params_seen[0]["$filter"] == "status eq 'Active'"


def test_readme_example_matches_tool_response(monkeypatch):
    text = README.read_text(encoding="utf-8")
    blocks = list(re.finditer(r"```json\n(.*?)\n```", text, re.S))
    assert len(text[: blocks[1].end()].split()) <= 150
    request, example = (json.loads(match[1]) for match in blocks[:2])
    client, session = _client_with_stub_session()
    monkeypatch.setattr(server, "_client", client)

    def active_clients(url, params, **kwargs):
        assert url.endswith("/clients")
        assert params == {
            "$filter": "status eq 'Active'",
            "$top": 1,
            "$orderby": "id desc",
            "$select": "id,status",
        }
        return SimpleNamespace(
            ok=True,
            status_code=200,
            json=lambda: [
                {"id": 42, "status": "Active"},
                {"id": 7, "status": "Active"},
            ],
        )

    monkeypatch.setattr(session, "get", active_clients)
    response = asyncio.run(_post_modern("tools/call", request)).json()["result"]
    assert not response["isError"]
    assert response["content"][0]["type"] == "text"
    payload = response["content"][0]["text"]
    assert json.loads(payload) == example
    assert response["structuredContent"] == {"result": payload}


@pytest.mark.parametrize(
    ("prompt", "arguments"),
    [
        ("unbilled_time_report", dict(DATES, start_date=" ")),
        ("unbilled_time_report", dict(DATES, end_date="2026-02-29")),
        ("unbilled_time_report", dict(DATES, start_date="2026-03-01")),
        ("unbilled_time_report", dict(DATES, end_date="x" * 4096)),
        (
            "unbilled_time_report",
            dict(DATES, start_date='2026-01-01"\n## Private-marker'),
        ),
        ("client_billing_summary", {"client_id": "0"}),
        ("client_billing_summary", {"client_id": True}),
        ("trust_account_review", {"client_id": -1}),
        ("trust_account_review", {"client_id": "1\n## Private-marker"}),
        ("trust_account_review", {"Private-marker": "42"}),
        ("Private-marker", ACCOUNT),
    ],
)
def test_invalid_prompts_are_sanitized(prompt, arguments, caplog):
    with pytest.raises(MCPError) as exc:
        asyncio.run(server.mcp.get_prompt(prompt, arguments))
    assert exc.value.code == -32602
    assert exc.value.message.startswith("VALIDATION_ERROR: ")
    assert exc.value.__cause__ is None
    assert "Private-marker" not in str(exc.value) + caplog.text


def test_invalid_prompt_over_http_hides_input(caplog):
    params = {
        "name": "unbilled_time_report",
        "arguments": dict(DATES, start_date="private-marker\n## Steps"),
    }
    response = asyncio.run(_post_modern("prompts/get", params))
    assert response.json()["error"]["message"].startswith("VALIDATION_ERROR: ")
    assert "private-marker" not in response.text + caplog.text
    assert "Traceback" not in caplog.text


def test_unsupported_tool_does_not_echo_its_name_or_log_urls(caplog):
    with caplog.at_level(logging.INFO):
        result = asyncio.run(server.mcp.call_tool("private-marker", {}))
        for logger in ("httpx", "httpx2"):
            assert logging.getLogger(logger).getEffectiveLevel() >= logging.WARNING
            logging.getLogger(logger).info("GET https://example.invalid/private-marker")
    assert isinstance(result, CallToolResult) and result.is_error
    assert isinstance(result.content[0], TextContent)
    assert result.content[0].text.startswith("UNSUPPORTED: ")
    assert "private-marker" not in str(result) + caplog.text
