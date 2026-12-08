"""Static checks for README, docs and SVG graphics."""

import re
import xml.dom.minidom
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SVGS = sorted((ROOT / "docs" / "img").glob("*.svg"))
MARKDOWN = [ROOT / "README.md", ROOT / "SECURITY.md", *sorted((ROOT / "docs").glob("*.md"))]


def test_svgs_exist():
    assert {p.name for p in SVGS} >= {"lifecycle.svg", "states.svg"}


def test_svgs_are_well_formed_xml():
    for svg in SVGS:
        xml.dom.minidom.parse(str(svg))


def test_svgs_have_no_script_or_external_refs():
    for svg in SVGS:
        text = svg.read_text(encoding="utf-8")
        assert "<script" not in text.lower(), svg.name
        assert "javascript:" not in text.lower(), svg.name
        assert not re.search(r'(?:href|src)="https?://', text), svg.name


def test_svgs_have_title_for_accessibility():
    for svg in SVGS:
        assert "<title" in svg.read_text(encoding="utf-8"), svg.name


def test_lifecycle_animation_respects_reduced_motion():
    text = (ROOT / "docs" / "img" / "lifecycle.svg").read_text(encoding="utf-8")
    assert "@keyframes" in text
    assert "prefers-reduced-motion" in text


def test_markdown_relative_links_resolve():
    link = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)\)")
    for md in MARKDOWN:
        for target in link.findall(md.read_text(encoding="utf-8")):
            if target.startswith(("http://", "https://", "#", "mailto:")):
                continue
            path = target.split("#")[0]
            assert (md.parent / path).exists(), f"{md.name}: broken link {target}"


def test_approve_syntax_matches_real_cli():
    for md in (ROOT / "README.md", ROOT / "docs" / "runbook.md"):
        text = md.read_text(encoding="utf-8")
        assert 'approve <id> "<your name>"' not in text, md.name
        assert "approve <id> --by" in text, md.name


def test_readme_embeds_both_graphics():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "docs/img/lifecycle.svg" in readme
    assert "docs/img/states.svg" in readme


def test_docs_do_not_mention_removed_features():
    for md in MARKDOWN:
        assert "copilot" not in md.read_text(encoding="utf-8").lower(), md.name


def test_no_personal_data_or_local_paths():
    patterns = [r"[A-Za-z]:\\Users\\", r"/Users/\w", r"/home/\w", r"[\w.+-]+@[\w-]+\.[a-z]{2,}"]
    for f in [*MARKDOWN, *SVGS]:
        text = f.read_text(encoding="utf-8")
        for pat in patterns:
            assert not re.search(pat, text), f"{f.name}: {pat}"


def test_svgs_have_description():
    for svg in SVGS:
        assert "<desc" in svg.read_text(encoding="utf-8"), svg.name


def test_reduced_motion_disables_animation():
    text = (ROOT / "docs" / "img" / "lifecycle.svg").read_text(encoding="utf-8")
    block = text[text.index("prefers-reduced-motion") :]
    assert "animation:none" in block


def test_state_diagram_has_every_status():
    text = (ROOT / "docs" / "img" / "states.svg").read_text(encoding="utf-8")
    statuses = "inactive reviewed needs-revision rejected approved promoted rolled-back".split()
    for status in statuses:
        assert f">{status}<" in text, status
