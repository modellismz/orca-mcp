"""Minimal MCP client for the Orca server. Also a quick check that a setup works.

    ORCA_MCP_TOKEN=... python client.py https://orca-mcp.example.com/mcp            # list the tools and bots
    ORCA_MCP_TOKEN=... python client.py https://orca-mcp.example.com/mcp agent list # run `orca agent list`

Use your own server's address. Needs `pip install mcp==2.3.0`, or run it in this repo with `uv run`.
"""

import asyncio
import os
import sys

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client


async def main(url: str, *orca_args: str) -> int | str:
    headers = {"Authorization": f"Bearer {os.environ['ORCA_MCP_TOKEN']}"}
    # read=None: a command may take minutes to answer
    async with httpx2.AsyncClient(headers=headers, timeout=httpx2.Timeout(30, read=None)) as http:
        async with Client(streamable_http_client(url, http_client=http)) as client:
            if not orca_args:
                print("Tools:", ", ".join(tool.name for tool in (await client.list_tools()).tools))
            result = await client.call_tool("orca", {"args": list(orca_args) or ["bot", "list"]})
            if result.is_error:
                return result.content[0].text
            done = result.structured_content
            print(done["stdout"], end="")
            print(done["stderr"], end="", file=sys.stderr)
            return "timed out" if done["timed_out"] else done["exit_code"]


sys.exit(asyncio.run(main(*sys.argv[1:])))
