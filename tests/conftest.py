"""Offline discovery, rendering and error checks against the real MCP server."""

import asyncio
import inspect
import os
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests
from mcp import Client

# Importing the client resolves its credential. Avoid reading a developer's store.
with patch.dict(os.environ, BILL4TIME_API_KEY="synthetic-offline"):
    from bill4time_mcp import client, server


@pytest.fixture
def tool_samples():
    strings = {
        "start_date": "2026-01-01",
        "end_date": "2026-01-31",
        "billing_method": "Hourly",
        "billing_status": "Ready For Billing",
    }
    return {
        tool.name: {
            key: 42 if key.endswith("_id") else strings[key]
            for key in tool.input_schema.get("required", [])
        }
        for tool in asyncio.run(server.mcp.list_tools())
    }


def _expected_metadata(tools):
    """Read Python signatures independently of the served resource and JSON schemas."""
    metadata = {}
    for tool in tools:
        params = inspect.signature(getattr(server, tool.name)).parameters
        if "top" not in params:
            continue
        assert params["top"].default == client.DEFAULT_LIST_LIMIT
        bounds = {
            "top": {
                "default": client.DEFAULT_LIST_LIMIT,
                "minimum": 1,
                "maximum": client.MAX_LIST_LIMIT,
            }
        }
        if "skip" in params:
            bounds["skip"] = {"default": params["skip"].default, "minimum": 0}
        metadata[tool.name] = {
            "pagination": {
                "class": server.OFFSET_PAGINATION
                if "skip" in params
                else server.CAPPED_PAGINATION,
                "mode": "offset" if "skip" in params else "top-only",
                "parameters": bounds,
            }
        }
    return metadata


@pytest.fixture
def gold_adapter(monkeypatch, tool_samples):
    @asynccontextmanager
    async def factory(config):
        # Configure the example defaults in memory so the portable test stays unchanged.
        monkeypatch.setitem(config, "package", "bill4time_mcp")
        monkeypatch.setitem(config, "vendor", "bill4time")
        monkeypatch.setattr(client, "API_KEY", "synthetic-redaction-probe")
        vendor = client.Bill4TimeClient()
        monkeypatch.setattr(server, "_client", vendor)
        mutations = []
        statuses = {
            "AUTH_FAILED": 401,
            "PERMISSION_DENIED": 403,
            "NOT_FOUND": 404,
            "RATE_LIMITED": 429,
            "UPSTREAM_ERROR": 500,
            "UNSUPPORTED": 405,
            "CONFLICT": 409,
        }
        failure = None

        def request(method, url, **kwargs):
            if method != "GET":
                mutations.append(method)
            assert failure is not None, "Discovery should never read live data"
            if failure == "TIMEOUT":
                raise requests.Timeout(url)
            response = requests.Response()
            response.status_code = statuses[failure]
            response._content = b'{"code":"synthetic-redaction-probe"}'
            response.headers["Retry-After"] = url
            return response

        monkeypatch.setattr(vendor.session, "request", request)
        async with Client(server.mcp, mode="legacy") as session:

            async def error_probe(code, marker):
                nonlocal failure
                failure = code
                args = (
                    {"top": marker}
                    if code == "VALIDATION_ERROR"
                    else {"filter_expr": marker}
                )
                result = await session.call_tool("list_clients", args)
                assert result.is_error
                return result.content[0].text

            yield SimpleNamespace(
                server=server.mcp,
                client=session,
                metadata=_expected_metadata(await server.mcp.list_tools()),
                prompt_samples={
                    "unbilled_time_report": {
                        "start_date": "2026-01-01",
                        "end_date": "2026-01-31",
                    },
                    "client_billing_summary": {"client_id": "42"},
                    "trust_account_review": {"client_id": "42"},
                },
                tool_samples=tool_samples,
                mutations=mutations,
                error_probe=error_probe,
                stdio_env={
                    "BILL4TIME_API_KEY": "synthetic",
                    "BILL4TIME_MCP_USE_KEYRING": "0",
                },
            )
        assert not mutations

    return factory
