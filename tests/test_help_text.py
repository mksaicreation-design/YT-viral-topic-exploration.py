"""Micro-phase regression test: the "How the metrics work" help text
must render real line breaks — never literal escape sequences.

The test parses app.py with ast and evaluates the exact string the app
passes to st.markdown, so it checks what the user actually sees.
"""
import ast
import pathlib


def _metrics_help_value():
    source = pathlib.Path(__file__).resolve().parent.parent.joinpath("app.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "markdown" and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                and "Views/day" in node.args[0].value):
            return node.args[0].value
    raise AssertionError("metrics help markdown not found in app.py")


def test_no_literal_escape_sequences():
    value = _metrics_help_value()
    assert "\\n" not in value, "literal backslash-n would be displayed to the user"
    assert "\\\\" not in value, "literal double backslash would be displayed to the user"
    assert value.count("\n") == 5  # six bullets separated by real newlines
    assert value.count("- **") == 6


def test_wording_preserved_exactly():
    value = _metrics_help_value()
    for phrase in (
        "Views/day:** total views divided by the approximate age of the video.",
        "Views/subscribers:** compares video views with channel subscriber count.",
        "Viral score:** a heuristic for sorting candidates, not an official YouTube metric.",
        "Viral Potential Score (0–100):** a relative score using views/day, views/subscribers, and recency within this result set.",
        "Topic competition:** a low/medium/high proxy based on filtered candidate counts per keyword, not the whole YouTube market.",
        "Opportunity Score (0–100):** combines the relative viral score with the inverse of the observed competition proxy.",
    ):
        assert phrase in value, phrase[:50]
