"""Coverage report: is every module, client extension, fragment, object, config class ... named on some technical page?

The expected names are computed from the analysis data (nothing is hard-coded), so the report works for any project.
A name counts as covered when it appears, case-insensitively, anywhere in the generated .mdx files.
"""

from __future__ import annotations

from pathlib import Path


def build_coverage_report(expected: dict[str, list[str]], pages_root: Path) -> tuple[str, int]:
    text = "\n".join(p.read_text(encoding="utf-8", errors="ignore") for p in sorted(pages_root.rglob("*.mdx"))).lower()
    lines = ["# Documentation coverage report", "",
             "Each expected item comes from the analysis JSON. An item is covered when its name appears on a generated page.", "",
             "| Item type | Expected | Found | Missing |", "| :--- | ---: | ---: | ---: |"]
    detail: list[str] = []
    total_missing = 0
    for kind, names in expected.items():
        uniq = sorted({n for n in names if n})
        missing = [n for n in uniq if n.lower() not in text]
        total_missing += len(missing)
        lines.append(f"| {kind} | {len(uniq)} | {len(uniq) - len(missing)} | {len(missing)} |")
        if missing:
            detail += ["", f"## Missing: {kind}", ""] + [f"- `{n}`" for n in missing[:200]]
            if len(missing) > 200:
                detail.append(f"- … and {len(missing) - 200} more")
    return "\n".join(lines + detail) + "\n", total_missing
