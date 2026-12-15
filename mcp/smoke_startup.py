"""Verify the optional MCP extension starts, without calling any Binggo tool."""

import argparse
import asyncio
import sys
import tempfile
from importlib.metadata import version
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def probe(*, requirements_only: bool) -> None:
    # Outside the checkout: editable installs must not pass by accident
    # because of the current directory or a developer's PYTHONPATH.
    env = {"PYTHONPATH": str(Path(__file__).resolve().parent)} if requirements_only else {}
    with tempfile.TemporaryDirectory(prefix="binggo-mcp-smoke-") as cwd:
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "binggo_mcp"], env=env, cwd=cwd
        )
        async with asyncio.timeout(15):
            async with stdio_client(params) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    catalog = await session.list_tools()
                    if not any(tool.name == "summary_get" for tool in catalog.tools):
                        raise RuntimeError("MCP catalog is missing the summary_get descriptor")
    print(f"Binggo MCP startup OK (mcp {version('mcp')}; {len(catalog.tools)} tool descriptors)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requirements-only", action="store_true")
    asyncio.run(probe(requirements_only=parser.parse_args().requirements_only))
