"""docs/mcp-tools.md must match what the MCP server advertises (a contract snapshot)."""

from pathlib import Path

import pytest

from scripts import mcp_docs


def test_committed_mcp_docs_are_up_to_date() -> None:
    committed = mcp_docs.DOC_PATH.read_text(encoding="utf-8")

    assert committed == mcp_docs.generate(), "docs/mcp-tools.md is stale: run `make mcp-docs`"


def test_docs_cover_every_tool_resource_and_prompt() -> None:
    content = mcp_docs.generate()

    for tool in (
        "list_orders",
        "get_order",
        "find_unsynced_orders",
        "reconcile_with_erp",
        "upsert_order",
        "change_order_status",
        "mark_erp_synced",
    ):
        assert f"### {tool}\n" in content
    assert "`orderops://schema`" in content and "`orderops://status-rules`" in content
    assert "`investigate_order`" in content
    assert "| `items[].quantity` | integer | yes |" in content


def test_check_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "docs" / "mcp-tools.md"
    monkeypatch.setattr(mcp_docs, "DOC_PATH", path)

    assert mcp_docs.main(["--check"]) == 1  # missing
    assert mcp_docs.main([]) == 0
    assert mcp_docs.main(["--check"]) == 0
    path.write_text("edited by hand\n", encoding="utf-8")
    assert mcp_docs.main(["--check"]) == 1
    assert "run `make mcp-docs`" in capsys.readouterr().err


def test_type_labels_and_notes() -> None:
    assert mcp_docs.type_label({"enum": ["a", "b"]}) == r"`a` \| `b`"
    assert mcp_docs.type_label({"type": "array", "items": {"type": "string"}}) == "array of string"
    assert mcp_docs.type_label({}) == "any"
    assert mcp_docs.notes({"description": "A | B.", "maxItems": 3}) == r"A \| B; at most 3 item(s)"
    assert mcp_docs.hints(None) == "writes (no hints)"
