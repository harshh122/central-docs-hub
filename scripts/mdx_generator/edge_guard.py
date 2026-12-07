"""Remove arrows from model-written flowcharts when the analysis data does not support them.

The model sometimes draws a relation that looks plausible but that no data backs up (for example "packages/ui depends
on packages/sdk", or a call order between login classes). Two kinds of evidence are used, and a drawn arrow is removed
only when BOTH of its ends are known things and the data shows no link between them in either direction:

* modules, shared packages and client extensions: Gradle PROJECT dependencies, Java package dependencies, the
  `/o/<base URI>/` prefix in client-extension URLs and `@package/...` imports (see facts.py);
* classes of one module page: a class may point at another only if one of them is mentioned in the other's own data
  (injected services, calls, dependencies). The analysis has no call graph, so no order is ever implied.

Arrows to anything the guard cannot identify (a user, a browser, an external system) are always kept.
Public API: `guard_flowchart_edges(mdx, facts, page_classes) -> (mdx, removed)`.
"""

from __future__ import annotations

import re
from typing import Any

from .facts import category_has_evidence, has_evidence, resolve_categories, resolve_entity

_FENCE_RE = re.compile(r"(```mermaid\n)(.*?)(\n```)", re.DOTALL)
_DEF_RE = re.compile(r"\b([A-Za-z_]\w*)\s*(?:\[\[|\[\(|\(\(|\(\[|\{\{|\[|\(|\{)\s*\"?([^\"\]\)\}]+?)\"?\s*(?:\]\]|\)\]|\)\)|\]\)|\}\}|\]|\)|\})")
_EDGE_RE = re.compile(
    r"^\s*([A-Za-z_]\w*)(?:\s*(?:\[\[|\[\(|\(\(|\(\[|\{\{|\[|\(|\{)[^\n]*?(?:\]\]|\)\]|\)\)|\]\)|\}\}|\]|\)|\}))?"
    r"\s*(?:-->|---|-\.->|==>|--[^>\n|]*?-->)\s*(?:\|[^|\n]*\|\s*)?"
    r"([A-Za-z_]\w*)"
)


def _mentions(blob: str, name: str) -> bool:
    return bool(re.search(rf"\b{re.escape(name)}\b", blob))


# Boxes that stand for an outside caller, not a unit of the analysed code ("Incoming HTTP Request", "Browser" ...)
_ACTOR_RE = re.compile(r"\b(request|browser|user|caller|client|frontend|portal|platform|external|http)\b", re.I)


def guard_flowchart_edges(mdx: str, facts: dict[str, Any] | None, page_classes: dict[str, str] | None = None,
                          strict_groups: bool = False) -> tuple[str, list[str]]:
    """Return (mdx without unsupported arrows, list of removed arrows for the log).

    An arrow from a box to itself is always removed. With `strict_groups` (module pages), an arrow between two group
    boxes that are neither a class of the page nor a known module / package / extension is removed too, because the
    analysis has no call order that could back "filters trigger hooks" or "portlets intercept requests"; arrows that
    start or end at an outside caller (a request, a browser) or at a class of the page are kept.
    """
    removed: list[str] = []
    page_classes = page_classes or {}
    if not facts and not page_classes and not strict_groups:
        return mdx, removed

    def _fix(m: re.Match[str]) -> str:
        code = m.group(2)
        if not re.match(r"\s*(?:%%[^\n]*\n\s*)*(?:flowchart|graph)\b", code):
            return m.group(0)
        labels = {nid: lab.strip() for nid, lab in _DEF_RE.findall(code)}
        kept: list[str] = []
        for line in code.split("\n"):
            e = _EDGE_RE.match(line)
            if e:
                a, b = e.group(1), e.group(2)
                la, lb = labels.get(a, a), labels.get(b, b)
                ea = resolve_entity(facts, la) if facts else None
                eb = resolve_entity(facts, lb) if facts else None
                drop = False
                if a == b or (la == lb and la):
                    drop = True
                elif strict_groups and not (ea or eb) and la not in page_classes and lb not in page_classes \
                        and not (_ACTOR_RE.search(la) or _ACTOR_RE.search(lb)):
                    drop = True
                elif ea and eb and ea != eb and not has_evidence(facts or {}, ea, eb):
                    drop = True
                elif facts and ((ea or "").startswith("pkg:") != (eb or "").startswith("pkg:")) and (ea or eb):
                    pkg_key, other = (ea, lb) if (ea or "").startswith("pkg:") else (eb, la)
                    kinds = resolve_categories(other)
                    drop = bool(kinds) and not (ea and eb) and not category_has_evidence(facts, kinds, pkg_key)
                elif la in page_classes and lb in page_classes and la != lb:
                    drop = not (_mentions(page_classes[la], lb) or _mentions(page_classes[lb], la))
                if drop:
                    removed.append(f"{la} -> {lb}")
                    # keep the boxes that were defined inline on the dropped line (A["x"] --> B["y"])
                    kept += [f"    {d.group(0)}" for d in _DEF_RE.finditer(line)]
                    continue
            kept.append(line)
        return m.group(1) + "\n".join(kept) + m.group(3)

    return _FENCE_RE.sub(_fix, mdx), removed
