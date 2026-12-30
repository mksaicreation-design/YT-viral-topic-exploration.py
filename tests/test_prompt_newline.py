"""Micro-phase regression tests: the ChatGPT script-prompt builder must
join reference lines with a REAL newline (U+000A), never a literal
backslash-n. The separator is extracted from app.py via ast, so the
tests evaluate the exact runtime value the app uses.
"""
import ast
import pathlib

APP = pathlib.Path(__file__).resolve().parent.parent / "app.py"


def _joiner_and_fallback():
    source = APP.read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "reference_block" for t in node.targets
        ):
            value = node.value
            assert isinstance(value, ast.IfExp), "reference_block must keep its refs/fallback shape"
            call = value.body
            joiner = call.func.value.value
            fallback = value.orelse.value
            return joiner, fallback
    raise AssertionError("reference_block assignment not found in app.py")


REFS = [
    "- Title: Mars Latest | Channel: Space Lab | Views: 50,000 | Views/day: 900.1 | Published: 2026-12-20 | URL: https://youtu.be/en003",
    "- Title: مریخ پر زندگی کے آثار | Channel: سائنس ڈائجسٹ | Views: 9,001 | Views/day: 300.0 | Published: 2026-12-27 | URL: https://youtu.be/urdu2",
    "- Title: Black Holes | Channel: Cosmos | Views: 12,345 | Views/day: 411.5 | Published: 2026-12-28 | URL: https://youtu.be/en001",
]


def test_separator_is_actual_newline():
    joiner, _ = _joiner_and_fallback()
    assert joiner == "\n"
    assert [ord(c) for c in joiner] == [0x0A]


def test_references_on_separate_lines_no_literals():
    joiner, _ = _joiner_and_fallback()
    block = joiner.join(REFS)
    assert block.count("\n") == len(REFS) - 1
    assert ("\\" + "n") not in block
    assert block.split("\n") == REFS  # content and ordering unchanged


def test_urdu_and_unicode_intact():
    joiner, _ = _joiner_and_fallback()
    block = joiner.join(REFS)
    assert "مریخ پر زندگی کے آثار" in block
    assert "سائنس ڈائجسٹ" in block
    assert block.encode("utf-8").decode("utf-8") == block


def test_empty_reference_list_fallback():
    joiner, fallback = _joiner_and_fallback()
    block = joiner.join([]) if [] else fallback
    assert block == "No candidate video metadata available."


def test_prompt_structure_preserved():
    source = APP.read_text(encoding="utf-8")
    for marker in (
        "REFERENCE RESEARCH (metadata only; use as topic signals, not as text to copy)",
        "{reference_block}",
        "STRICT ORIGINALITY AND ACCURACY RULES",
        "Generated ChatGPT prompt",
        "chatgpt_original_script_prompt.txt",
    ):
        assert marker in source, marker
