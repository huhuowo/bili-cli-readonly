"""Security regression tests for bili-cli Read-Only Edition (防鱼灾只读版).

Verifies that all social / publishing / account-mutation write commands and MCP
write tools have been physically removed from the CLI command tree and MCP server.
"""

from __future__ import annotations

import ast
import pathlib

import typer

from bili_cli import main as cli_main


FORBIDDEN_ROOT_GROUPS = {"upload", "danmaku", "season", "autoreply"}

FORBIDDEN_COMMANDS = {
    # comments
    "bili comment post",
    "bili comment reply",
    "bili comment pin",
    "bili comment like",
    "bili comment delete",
    # video interactions
    "bili video like",
    "bili video coin",
    "bili video fav",
    "bili video triple",
    # dynamics
    "bili dynamic post",
    "bili dynamic delete",
    # DMs
    "bili dm send",
    # user social mutations
    "bili user follow",
    "bili user unfollow",
    "bili user block",
    "bili user unblock",
    # profile & favorite mutations
    "bili me fav-create",
    "bili me fav-copy",
    "bili me fav-move",
    "bili me fav-sort",
    "bili me fav-sort-videos",
    "bili me set-sign",
    "bili me set-name",
    "bili me set-avatar",
    # article publishing
    "bili article image",
    "bili article draft",
    "bili article publish",
    "bili article update",
    "bili article delete",
    "bili article embed",
}

EXPECTED_READONLY_COMMANDS = {
    "bili auth status",
    "bili video info",
    "bili video stats",
    "bili video subtitle",
    "bili video watch",
    "bili search video",
    "bili hot popular",
    "bili feed recommend",
    "bili feed timeline",
    "bili comment list",
    "bili dynamic list",
    "bili user info",
    "bili me show",
    "bili me fav-videos",
    "bili data overview",
    "bili schema",
}


def _all_cli_commands() -> set[str]:
    group = typer.main.get_command(cli_main.app)
    return {item["command"] for item in cli_main._describe(group, [])}


def test_no_forbidden_write_commands_registered() -> None:
    commands = _all_cli_commands()
    for grp in FORBIDDEN_ROOT_GROUPS:
        prefix = f"bili {grp}"
        leaked = [c for c in commands if c == prefix or c.startswith(prefix + " ")]
        assert not leaked, f"Forbidden write command group leaked: {leaked}"

    leaked_cmds = sorted(commands & FORBIDDEN_COMMANDS)
    assert not leaked_cmds, f"Forbidden write commands leaked: {leaked_cmds}"


def test_core_readonly_commands_preserved() -> None:
    commands = _all_cli_commands()
    missing = sorted(EXPECTED_READONLY_COMMANDS - commands)
    assert not missing, f"Expected read-only commands missing: {missing}"


def test_mcp_server_exposes_no_write_tools() -> None:
    mcp_path = pathlib.Path(cli_main.__file__).with_name("mcp_server.py")
    tree = ast.parse(mcp_path.read_text(encoding="utf-8"))
    defined_funcs = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    forbidden_tools = {"post_comment", "reply_comment", "send_dm", "post_dynamic"}
    leaked = sorted(defined_funcs & forbidden_tools)
    assert not leaked, f"Forbidden MCP write tools leaked: {leaked}"
