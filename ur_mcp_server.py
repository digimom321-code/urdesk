"""URDesk's four tools, served over stdio from the configured workspace."""

import logging
import os
import sys
from typing import Annotated, Any, Literal

# FastMCP otherwise reads the launching client's working-directory .env file.
os.environ["FASTMCP_ENV_FILE"] = os.devnull
os.environ.setdefault("FASTMCP_CHECK_FOR_UPDATES", "off")
logging.basicConfig(stream=sys.stderr, level=logging.INFO)

from fastmcp import FastMCP
from pydantic import Field

from ur import desk


mcp = FastMCP("URDesk")


@mcp.tool
def harvest(queue: str, budget_minutes: Annotated[float, Field(gt=0, allow_inf_nan=False)],
            dry_run: bool = False) -> dict[str, Any]:
    """Collect the voice or lit queue, or an absolute literature CSV, within the given budget."""
    return desk.harvest({"queue": queue, "budget_minutes": budget_minutes, "dry_run": dry_run})


@mcp.tool(annotations={"readOnlyHint": True})
def status() -> dict[str, Any]:
    """Read current ledger distributions, host cooldowns and configured proxy success flags."""
    return desk.status()


@mcp.tool(annotations={"readOnlyHint": True})
def attach_check(dry_run: Literal[True] = True) -> dict[str, Any]:
    """Check existing attachment candidates and their SHA-256 offline, without writing anything."""
    return desk.attach_check({"dry_run": dry_run})


@mcp.tool(annotations={"readOnlyHint": True})
def voice_report() -> dict[str, Any]:
    """Read the saved VOICE_ALL.md totals, per-lane results and unresolved reason counts."""
    return desk.voice_report()


if __name__ == "__main__":
    mcp.run(transport="stdio", show_banner=False)
