"""Technical-documentation enrichment (used ONLY for `doc_kind == "technical"` pages).

Everything here is deterministic (no LLM):

1. A fixed GovCon360 Mermaid theme injected into every technical diagram, so the palette is the same everywhere
   and the model never has to remember colours. Only diagrams are touched; the site theme / custom.css is not.
2. A relationship graph between module pages, client-extension pages and fragment pages, built from evidence in the
   analysis (module-to-module package use, and the backend endpoints a frontend unit calls, matched to the module
   whose folder carries the endpoint's base path). Nothing is guessed: an endpoint that cannot be matched is shown as
   "not resolved from the analysis".
3. A "How this page connects" section (diagram + linked tables) appended to every page, and the
   `connections` / `links` payload fields the model uses to write inline links.
4. A repair for generic front-matter descriptions.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
from typing import Any

from .config import logger
from .diagram_simplify import TABLE_CAPTION, simplify_flowchart
from .edge_guard import guard_flowchart_edges

# --------------------------------------------------------------------------------------------------------------------
# 1. Diagram theme (GovCon360 palette, sampled from the product site: hero blue #3D63E0, white, light-blue tints)
# --------------------------------------------------------------------------------------------------------------------
BRAND = {
    "primary": "#3D63E0",
    "primary_dark": "#2A49B8",
    "primary_light": "#9DB2F2",
    "tint": "#EAF0FF",
    "tint_2": "#F5F8FF",
    "navy": "#1B2A5C",
    "line": "#5F7BE0",
    "white": "#FFFFFF",
}

_THEME_VARS = {
    "primaryColor": BRAND["primary"],
    "primaryTextColor": BRAND["white"],
    "primaryBorderColor": BRAND["primary_dark"],
    "secondaryColor": BRAND["tint"],
    "secondaryTextColor": BRAND["navy"],
    "secondaryBorderColor": BRAND["primary_light"],
    "tertiaryColor": BRAND["tint_2"],
    "tertiaryTextColor": BRAND["navy"],
    "tertiaryBorderColor": BRAND["primary_light"],
    "lineColor": BRAND["line"],
    "textColor": BRAND["navy"],
    "titleColor": BRAND["navy"],
    "clusterBkg": BRAND["tint"],
    "clusterBorder": BRAND["primary_light"],
    "edgeLabelBackground": BRAND["tint"],
    "nodeBorder": BRAND["primary_dark"],
    "noteBkgColor": BRAND["tint"],
    "noteTextColor": BRAND["navy"],
    "noteBorderColor": BRAND["primary_light"],
    "actorBkg": BRAND["primary"],
    "actorTextColor": BRAND["white"],
    "actorBorder": BRAND["primary_dark"],
    "actorLineColor": BRAND["primary_light"],
    "signalColor": BRAND["line"],
    # message text sits on the page background in sequence diagrams, so it uses a mid-tone blue that stays
    # readable in both the light and the dark Docusaurus colour mode
    "signalTextColor": "#6F86E6",
    "labelBoxBkgColor": BRAND["tint"],
    "labelBoxBorderColor": BRAND["primary"],
    "labelTextColor": BRAND["navy"],
    "loopTextColor": "#6F86E6",
    "activationBkgColor": BRAND["tint"],
    "activationBorderColor": BRAND["primary"],
    "sequenceNumberColor": BRAND["white"],
    # ER entity rows: white text, so the row fills must be dark enough (the near-white default hid the text)
    "rowOdd": "#2F52C7",
    "rowEven": "#4F73E6",
    "attributeBackgroundColorOdd": "#2F52C7",
    "attributeBackgroundColorEven": "#4F73E6",
}

# Arrow labels: a light tint box with navy text (readable in the light and the dark colour mode, and lighter than the
# earlier solid blue boxes). The CSS forces it for every label variant (HTML and SVG) in case a Mermaid version differs.
# It is scoped by Mermaid to the diagram it belongs to.
_EDGE_LABEL_CSS = (
    ".edgeLabel,.edgeLabel p,.edgeLabel span,.edgeLabel div,.edgeLabel .label,.edgeLabel .label span,"
    ".edgeLabel .label p,.labelBkg{background-color:" + BRAND["tint"] + "!important;color:" + BRAND["navy"] + "!important;"
    "fill:" + BRAND["navy"] + "!important}.edgeLabel rect{fill:" + BRAND["tint"] + "!important;opacity:1!important}"
    ".edgeLabel text,.edgeLabel tspan{fill:" + BRAND["navy"] + "!important}"
)

MERMAID_INIT = "%%{init: " + json.dumps(
    {"theme": "base", "themeVariables": _THEME_VARS, "themeCSS": _EDGE_LABEL_CSS,
     # flowcharts: straight elbows, tighter spacing and wrapped labels keep a diagram narrow enough to read at page width
     "flowchart": {"curve": "linear", "nodeSpacing": 40, "rankSpacing": 50, "padding": 10, "wrappingWidth": 200,
                   "useMaxWidth": True},
     # used only when the site registers the ELK layout (see docusaurus/src/clientModules/mermaidElk.js); ignored otherwise
     "elk": {"nodePlacementStrategy": "NETWORK_SIMPLEX", "mergeEdges": False},
     # wrap note/message text inside its box instead of letting it spill out; narrower lanes keep 5-6 participants on screen
     "sequence": {"wrap": True, "noteMargin": 12, "width": 170, "actorMargin": 50, "useMaxWidth": True}},
    separators=(",", ":")
).replace('"', "'") + "}%%"

# Classes available to deterministic diagrams (appended to flowchart code only)
FLOW_CLASSDEFS = (
    f"    classDef subject fill:{BRAND['primary_dark']},stroke:{BRAND['navy']},color:#FFFFFF,stroke-width:3px;\n"
    f"    classDef soft fill:{BRAND['tint']},stroke:{BRAND['primary_light']},color:{BRAND['navy']};\n"
    f"    classDef ext fill:#FFFFFF,stroke:{BRAND['primary']},color:{BRAND['navy']},stroke-dasharray:5 4;\n"
)

_MERMAID_FENCE_RE = re.compile(r"```mermaid[ \t]*\r?\n(.*?)\r?\n```", re.DOTALL | re.IGNORECASE)
_INIT_RE = re.compile(r"^\s*%%\{.*?\}%%\s*\r?\n?", re.DOTALL | re.MULTILINE)

# The model sometimes opens the fence with the diagram type instead of `mermaid` (```sequenceDiagram, ```flowchart TD).
# Docusaurus then shows the source as plain code. These blocks are rewritten to ```mermaid before anything else runs.
_DIAGRAM_KEYWORDS = ("sequenceDiagram", "flowchart", "graph", "erDiagram", "classDiagram", "stateDiagram-v2",
                     "stateDiagram", "gantt", "pie", "mindmap", "journey", "timeline")
_MISFENCED_RE = re.compile(
    r"^```[ \t]*(" + "|".join(re.escape(k) for k in _DIAGRAM_KEYWORDS) + r")(?![\w-])([^\n`]*)\r?\n(.*?)\r?\n```[ \t]*$",
    re.DOTALL | re.MULTILINE)
_STRAY_FENCE_RE = re.compile(r"^```[ \t]*(?:" + "|".join(re.escape(k) for k in _DIAGRAM_KEYWORDS) + r")(?![\w-])", re.MULTILINE)


def normalize_mermaid_fences(mdx: str) -> str:
    """Rewrite ```sequenceDiagram / ```flowchart TD / ```erDiagram ... fences to ```mermaid with the type as first line."""
    def _repl(m: re.Match[str]) -> str:
        kind, rest, body = m.group(1), m.group(2).strip(), m.group(3)
        first = next((ln.strip() for ln in body.split("\n") if ln.strip() and not ln.strip().startswith("%%")), "")
        if first.lower().startswith(kind.lower()):         # the model also wrote the type inside the block
            return f"```mermaid\n{body}\n```"
        return f"```mermaid\n{(kind + ' ' + rest).strip()}\n{body}\n```"
    return _MISFENCED_RE.sub(_repl, mdx)


def stray_diagram_fences(mdx: str) -> int:
    """How many diagram-type fences are still not ```mermaid (should be 0 after normalize_mermaid_fences)."""
    return len(_STRAY_FENCE_RE.findall(mdx))



def _ensure_diagram_header(code: str) -> str:
    """A ```mermaid block whose first line is not a diagram type gets one (sequence if it reads like one, else flowchart)."""
    lines = code.split("\n")
    first = next((ln for ln in lines if ln.strip() and not ln.strip().startswith("%%")), "")
    if not first or first.strip().startswith(_DIAGRAM_KEYWORDS):
        return code
    if re.match(rf"^\s*(?:participant|actor)\s+\w|^\s*{_SEQ_ID}\s*{_SEQ_ARROW}", first, re.I):
        return "sequenceDiagram\n" + code
    if re.match(r"^\s*subgraph\b", first) or re.search(r"-->|---|-\.->|==>", first):
        return "flowchart TD\n" + code
    return code


# --------------------------------------------------------------------------------------------------------------------
# Diagram repair: the model's Mermaid is cleaned line by line. Everything here was checked against Mermaid's real parser.
# --------------------------------------------------------------------------------------------------------------------
_SEQ_KEYWORDS = (
    "participant", "actor", "note", "loop", "end", "alt", "else", "opt", "par", "and", "rect", "autonumber",
    "activate", "deactivate", "title", "box", "critical", "break", "option", "link", "links", "create", "destroy",
)
_SEQ_ARROW = r"(?:-->>|->>|-->|->|--x|-x|--\)|-\))"
_SEQ_ID = r"[A-Za-z_][\w.]*"
_SEQ_MESSAGE_OK = re.compile(rf"^\s*{_SEQ_ID}\s*{_SEQ_ARROW}[+-]?\s*{_SEQ_ID}\s*:.*$")
_SEQ_NOTE_OK = re.compile(r"^\s*Note\s+(?:left of|right of|over)\s+[\w.,\s]+:.*$", re.I)
_SEQ_DECL_OK = re.compile(rf"^\s*(?:participant|actor)\s+{_SEQ_ID}(?:\s+as\s+.+)?\s*$")
_SEQ_BLOCK_OK = re.compile(r"^\s*(?:loop|alt|else|opt|par|and|rect|critical|break|option|box|end|autonumber|title|activate|deactivate|create|destroy|link|links)\b.*$", re.I)
# flowchart-style arrows written inside a sequence diagram
_SEQ_LABELLED_RE = re.compile(rf"^(\s*)({_SEQ_ID})\s*--+\s*([^>\-\s][^>]*?)\s*-{{1,2}}>{{1,2}}\s*({_SEQ_ID})\s*(?::\s*(.*))?$")
_SEQ_LONG_ARROW_RE = re.compile(r"(?<=[\w.\"])-{3,}>{1,2}(?=\s*[\w.\"])")
_SEQ_SPACED_ARROW_RE = re.compile(r"(--?)\s+(>>?)")
_SEQ_ALIAS_ONLY_RE = re.compile(rf"^(\s*)(?:({_SEQ_ID})\s+)?({_SEQ_ID})\s+as\s+(.+)$")
_SEQ_DECL_QUOTED_RE = re.compile(rf'^(\s*)(participant|actor)\s+({_SEQ_ID})\s+as\s+"(.*)"\s*$')
_SEQ_TEXT_LINE_RE = re.compile(rf"^(\s*(?:Note\s+(?:left of|right of|over)\s+[\w.,\s]+|{_SEQ_ID}\s*{_SEQ_ARROW}[+-]?\s*{_SEQ_ID})\s*:)\s*(.*)$", re.I)
_EDGE_LABEL_SPECIAL_RE = re.compile(r"\|([^|\"\n]*[()\[\]{}][^|\"\n]*)\|")
_NODE_LABEL_SPECIAL_RE = re.compile(r"(\b[A-Za-z_][\w]*)\[([^\]\"\n\[]*[()/:&,][^\]\"\n\[]*)\]")
_STYLE_LINE_RE = re.compile(r"^\s*(?:style\s+[\w.,\-]+\s+\S|classDef\s+\S|linkStyle\s+\S|class\s+[\w.,\-]+\s+[\w\-]+\s*;?\s*$)")
_FLOW_KEYWORD_RE = re.compile(
    r"^\s*(?:(?:flowchart|graph)\s+(?:TB|TD|BT|RL|LR)\b|subgraph\s+\S|end\s*(?:%%.*)?$|direction\s+(?:TB|TD|BT|RL|LR)\b|"
    r"click\s+\w|classDef\s+\S|class\s+[\w.,\-]+\s+[\w\-]+\s*;?\s*$|style\s+[\w.,\-]+\s+\S|linkStyle\s+\S)")

_FL_ID = r"[\w.]+(?:-[\w.]+)*"
_FL_NODE = rf"{_FL_ID}S?(?:::: ?\w+|:::\w+)?"
_FL_LINK = r"(?:<)?(?:-{2,}>{1,2}|={2,}>|-\.+->?|-{3,}|={3,}|~{3,}|--[xo])(?:\s*L)?"
_FL_STATEMENT_RE = re.compile(rf"^{_FL_NODE}(?:\s*(?:&|{_FL_LINK})\s*{_FL_NODE})*;?$")


def _flow_normalise(line: str) -> str:
    t = re.sub(r'"[^"]*"', "Q", line.strip())
    t = re.sub(r"\[\[.*?\]\]|\[\(.*?\)\]|\(\(.*?\)\)|\(\[.*?\]\)|\{\{.*?\}\}|\[[/\\].*?[/\\]\]|(?<=\w)>[^\]]*\]|\[.*?\]|\(.*?\)|\{.*?\}", "S", t)
    t = re.sub(r"\|[^|]*\|", "L", t)
    t = re.sub(r"--\s+[^->]+?\s+-->", "-->", t)
    t = re.sub(r"-\.\s+[^.]+?\s+\.->", "-.->", t)
    t = re.sub(r"==\s+[^=>]+?\s+==>", "==>", t)
    t = re.sub(r"@\{[^}]*\}", "", t)
    return t.strip()


def _flow_line_ok(line: str) -> bool:
    s = line.strip()
    if not s or s.startswith("%%") or _FLOW_KEYWORD_RE.match(s):
        return True
    return bool(_FL_STATEMENT_RE.match(_flow_normalise(s)))


def _repair_sequence(lines: list[str]) -> list[str]:
    out: list[str] = []
    for ln in lines:
        s = ln.strip()
        if not s or s.startswith("%%") or s == "sequenceDiagram":
            out.append(ln)
            continue
        if re.search(r"--?\s+>>?", ln):
            ln = _SEQ_SPACED_ARROW_RE.sub(lambda m: m.group(1) + m.group(2), ln)
        ln = _SEQ_LONG_ARROW_RE.sub("-->>", ln)
        m = _SEQ_LABELLED_RE.match(ln)
        if m:
            ind, a, label, b, text = m.groups()
            ln = f"{ind}{a}-->>{b}: {(text or label).strip()}"
        mq = _SEQ_DECL_QUOTED_RE.match(ln)
        if mq:                                            # quoted aliases are shown WITH their quotes: remove them
            ln = f"{mq.group(1)}{mq.group(2)} {mq.group(3)} as {mq.group(4)}"
        elif not s.lower().startswith(_SEQ_KEYWORDS) and _SEQ_ALIAS_ONLY_RE.match(ln):
            ind, _typo, ident, rest = _SEQ_ALIAS_ONLY_RE.match(ln).groups()
            ln = f"{ind}participant {ident} as {rest.strip().strip(chr(34))}"
        elif s.lower().startswith(("participant", "actor")) and ' as "' in ln:
            ln = re.sub(r'\s+as\s+"(.*)"\s*$', lambda mm: " as " + mm.group(1), ln)
        mt = _SEQ_TEXT_LINE_RE.match(ln)
        if mt:                                            # ';' ends a statement in sequence diagrams
            ln = mt.group(1) + " " + mt.group(2).replace(";", ",")
        if not (_SEQ_MESSAGE_OK.match(ln) or _SEQ_NOTE_OK.match(ln) or _SEQ_DECL_OK.match(ln) or _SEQ_BLOCK_OK.match(ln)):
            continue                                      # a line Mermaid cannot read: drop it, keep the diagram
        out.append(ln)
    return out


def _repair_flowchart(lines: list[str]) -> list[str]:
    # 1. `end` followed by text on the same line, and a stray extra id before a node:  `end CE calls UI`, `F RF["x"]`
    split: list[str] = []
    for ln in lines:
        m = re.match(r"^(\s*)end\s+(?![-=.~<&|\[({>])(\S.*)$", ln)
        if m and not re.match(r"^\s*end\s*(?:%%.*)?$", ln):
            split += [f"{m.group(1)}end", f"{m.group(1)}{m.group(2)}"]
        else:
            split.append(ln)
    defined: set[str] = set()
    for ln in split:
        for ident in re.findall(r"(?<![\w.\-])([\w.]+(?:-[\w.]+)*)\s*[\[\(\{>]", ln):
            defined.add(ident)
        for ident in re.findall(r"^\s*([\w.]+)\s*(?:-->|---|-\.|==)", ln):
            defined.add(ident)
    out: list[str] = []
    for ln in split:
        if ln.strip().startswith("%%") or _STYLE_LINE_RE.match(ln):
            continue                                      # the model must not colour diagrams; the theme does it
        ln = _EDGE_LABEL_SPECIAL_RE.sub(lambda m: '|"' + m.group(1) + '"|', ln)

        def _q(m: re.Match[str]) -> str:
            inner = m.group(2)
            return m.group(0) if (inner.startswith("(") and inner.endswith(")")) else f'{m.group(1)}["{inner}"]'
        ln = _NODE_LABEL_SPECIAL_RE.sub(_q, ln)
        ms = re.match(rf"^(\s*)({_FL_ID})\s+({_FL_ID}\s*[\[\(\{{].*)$", ln)
        if ms and not _FLOW_KEYWORD_RE.match(ln):
            ln = ms.group(1) + ms.group(3)                # `F RF["x"]` -> `RF["x"]`
        if not _flow_line_ok(ln):
            mp = re.match(rf"^\s*({_FL_ID})\s+([A-Za-z][A-Za-z ,'/&-]*?)\s+({_FL_ID})\s*$", ln)   # `CE calls UI`
            if mp and mp.group(1) in defined and mp.group(3) in defined:
                ln = f"    {mp.group(1)} -->|{mp.group(2).strip()}| {mp.group(3)}"
            else:
                continue
        out.append(ln)
    # 2. balance subgraph / end
    depth = 0
    balanced: list[str] = []
    for ln in out:
        s = ln.strip()
        if re.match(r"^subgraph\b", s):
            depth += 1
        elif re.match(r"^end\s*$", s):
            if depth == 0:
                continue
            depth -= 1
        balanced.append(ln)
    balanced += ["    end"] * depth
    return balanced


def repair_mermaid(code: str) -> str:
    """Fix the syntax slips the model makes most often. Valid diagrams pass through unchanged."""
    lines = code.split("\n")
    first = next((ln.strip() for ln in lines if ln.strip() and not ln.strip().startswith("%%")), "")
    kind = first.split()[0] if first else ""
    if kind == "sequenceDiagram":
        return "\n".join(_repair_sequence(lines))
    if kind in ("flowchart", "graph"):
        return "\n".join(_repair_flowchart(lines))
    return code


# --- ER diagrams: keep only what the page's own data supports ---------------------------------------------------------
_ER_REL_RE = re.compile(r"^\s*(\w+)\s+(\S*--\S*)\s+(\w+)\s*(?::\s*(.*))?$")
_ER_ENTITY_RE = re.compile(r"^\s*(\w+)\s*\{\s*$")
_ER_NOTE = ("*The relationship lines and cardinalities in this diagram are inferred from entity names; "
            "the source does not state them.*")


def _norm_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text).lower())


def ground_er_diagram(code: str, evidence: str) -> str | None:
    """Drop entities / attributes that do not appear in `evidence` (normalised page data); remove key markers.
    Returns None when fewer than two entities survive."""
    lines = code.split("\n")
    entities: dict[str, list[tuple[str, str]]] = {}
    rels: list[tuple[str, str, str, str]] = []
    i = 0
    while i < len(lines):
        ln = lines[i]
        m = _ER_ENTITY_RE.match(ln)
        if m:
            name, attrs = m.group(1), []
            i += 1
            while i < len(lines) and "}" not in lines[i]:
                p = lines[i].split()
                if len(p) >= 2:
                    attrs.append((p[0], p[1]))
                i += 1
            entities.setdefault(name, []).extend(attrs)
        else:
            r = _ER_REL_RE.match(ln)
            if r and "erDiagram" not in ln:
                rels.append((r.group(1), r.group(2), r.group(3), (r.group(4) or "").strip()))
                entities.setdefault(r.group(1), [])
                entities.setdefault(r.group(3), [])
        i += 1
    kept = {n: [(t, a) for t, a in attrs if _norm_key(a) and _norm_key(a) in evidence]
            for n, attrs in entities.items() if _norm_key(n) and _norm_key(n) in evidence}
    rels = [r for r in rels if r[0] in kept and r[2] in kept]
    connected = {r[0] for r in rels} | {r[2] for r in rels}
    kept = {n: a for n, a in kept.items() if a or n in connected}
    if len(kept) < 2:
        return None
    out = ["erDiagram"]
    for a, card, b, label in rels:
        out.append(f"    {a} {card} {b} : {label or 'relates to'}")
    for n, attrs in kept.items():
        if attrs:
            out.append(f"    {n} {{")
            out += [f"        {t} {a}" for t, a in attrs]
            out.append("    }")
        else:
            out.append(f"    {n} {{")
            out.append("    }")
    return "\n".join(out)


def _fence(code: str) -> str:
    """One themed ```mermaid fence. The shared box styles are appended when a piece uses them."""
    classdefs = FLOW_CLASSDEFS if re.search(r":::(?:subject|soft|ext)\b", code) and "classDef" not in code else ""
    return f"```mermaid\n{MERMAID_INIT}\n{code}\n{classdefs}```"


def theme_mermaid_blocks(mdx: str, sanitize: bool = False, evidence: str | None = None) -> str:
    """Give every ```mermaid block the GovCon360 theme (any init directive the model wrote is replaced).

    `sanitize=True` is for diagrams the MODEL wrote: it also repairs syntax, removes the model's own colours,
    keeps flowcharts small (a large one becomes an overview plus one detail diagram per group) and,
    when `evidence` (normalised page data) is given, grounds ER diagrams in that data.
    """
    mdx = normalize_mermaid_fences(mdx)

    def _repl(m: re.Match[str]) -> str:
        code = _INIT_RE.sub("", m.group(1), count=1).strip("\n")
        note = ""
        pieces: list[tuple[str | None, str]] = [(None, code)]
        if sanitize:
            code = repair_mermaid(_ensure_diagram_header(code))
            pieces = [(None, code)]
            if code.lstrip().startswith("erDiagram") and evidence is not None:
                grounded = ground_er_diagram(code, evidence)
                if grounded is None:
                    return ""
                code, note = grounded, "\n\n" + _ER_NOTE
                pieces = [(None, code)]
            elif code.lstrip().startswith(("flowchart", "graph")):
                pieces = simplify_flowchart(code)
        out: list[str] = []
        for caption, piece in pieces:
            if caption == TABLE_CAPTION:          # a ready-made Markdown table, not diagram code
                out.append(piece)
                continue
            out.append((caption + "\n\n" if caption else "") + _fence(piece))
        return "\n\n".join(out) + note
    return _MERMAID_FENCE_RE.sub(_repl, mdx)


def themed_flowchart(code_lines: list[str], direction: str = "LR") -> str:
    """Build a themed fenced flowchart from node/edge lines (use classes `subject`, `soft`, `ext`)."""
    body = "\n".join(f"    {ln}" for ln in code_lines)
    return f"```mermaid\n{MERMAID_INIT}\nflowchart {direction}\n{body}\n{FLOW_CLASSDEFS}```"  # classDefs always included here

# --------------------------------------------------------------------------------------------------------------------
# 1b. "Scope and Further Reading": what a page does not cover, WHY, and where to look instead
# --------------------------------------------------------------------------------------------------------------------
SCOPE_HEADING = "Scope and Further Reading"
SCOPE_INTRO = ("This page explains how the code is structured and how its parts work together. The topics below sit outside "
               "what the source code alone can show; each row says why, and where to look next.")
SCOPE_HEADER = ["| Topic | Why it is not covered here | Where to look |", "| :--- | :--- | :--- |"]

# (pattern, reason, where). First match wins. Used for the fixed text of generated pages and as a safety net when the
# model writes the section as plain sentences instead of the table the prompt asks for.
_SCOPE_RULES: list[tuple[str, str, str]] = [
    (r"schedul|cron|frequency|polling|interval|timing|how often",
     "How often a job runs is set in the deployed environment, not in the source code.",
     "The scheduler or job settings of the environment where it runs."),
    (r"\btests?\b|unit test|test suite|coverage",
     "Tests are kept apart from the application code that this page describes.",
     "The test folders of this unit in the repository."),
    (r"schema|payload|table|column|csv|json|structure|format|contents|fields",
     "These are held in data files or in the database, not in code, so the code alone does not reveal their shape.",
     "The data files or database definitions of this unit in the repository."),
    (r"endpoint|\burl|\bhost|microservice|backend|query param|api\b|service",
     "The target is chosen at runtime or belongs to another service, so it cannot be named from the code.",
     "The documentation of the service that owns it (see Related pages)."),
    (r"environment|secret|credential|setting|propert|variable|configur|\bkey",
     "Values are supplied per environment by the deployment platform and are deliberately kept out of these docs.",
     "The deployment platform's configuration for this environment."),
    (r"\blogs?\b|logging|monitor|metric|health|observab|alert",
     "Logging and monitoring are handled by the platform setup, not by this unit's own code.",
     "The platform's logging and monitoring tools."),
    (r"error|fail|retry|timeout|exception|fallback",
     "No failure handling is written in this unit's own code, so there is nothing here to describe.",
     "The calling component or the platform runtime."),
    (r"permission|\brole|auth|token|security|access",
     "Access rules are enforced by the platform's authentication layer rather than by this unit.",
     "The Authentication Overview section of these docs."),
    (r"stor|persist|database|cache|\bdata\b",
     "Where data is kept is decided by the platform or the services this unit calls, not by this unit's code.",
     "The Data Architecture section of these docs."),
]
_SCOPE_DEFAULT = ("This detail is not stated in the source code this page is built from, so it is left out rather than guessed.",
                  "The source files of this unit in the repository.")
_SCOPE_HEAD_RE = re.compile(
    r"^##[ \t]+(?:What the Analysis Does Not Show|What This Page Does Not (?:Show|Cover)|Scope and Further Reading|Known Limitations)[ \t]*$",
    re.MULTILINE | re.IGNORECASE)
_SCOPE_LEAD_RE = re.compile(
    r"^(?:the\s+)?(?:analysis|documentation|json|data)\s+(?:does\s+not|doesn't|did\s+not|cannot|can't|is\s+silent\s+on)\s+"
    r"(?:show|state|say|record|include|describe|specify|contain|reveal|capture|expose)\s+(?:the\s+|whether\s+|how\s+|what\s+|which\s+)?",
    re.IGNORECASE)


def scope_row(topic: str, reason: str | None = None, where: str | None = None) -> str:
    """One table row. Reason and pointer are chosen from the topic text when not given."""
    t = _SCOPE_LEAD_RE.sub("", topic.strip().rstrip(".").strip())
    t = t[:1].upper() + t[1:] if t else "Further detail"
    if reason is None or where is None:
        low = t.lower()
        r, w = next(((rr, ww) for pat, rr, ww in _SCOPE_RULES if re.search(pat, low)), _SCOPE_DEFAULT)
        names = re.findall(r"`([^`]{2,80})`", t)
        if names and where is None:
            w = f"`{names[0]}` in the repository."
        reason, where = reason or r, where or w
    return f"| {_cell_keep_code(t)} | {_cell(reason)} | {_cell(where)} |"


def _cell_keep_code(text: str) -> str:
    return text.replace("|", "\\|").replace("{", "&#123;").replace("}", "&#125;").replace("<", "&lt;").replace("\n", " ")


def build_scope_section(rows: list[tuple[str, str | None, str | None]]) -> str:
    """The closing section of a page. Returns '' when there is nothing to say."""
    if not rows:
        return ""
    out = [f"## {SCOPE_HEADING}", "", SCOPE_INTRO, ""] + SCOPE_HEADER
    out += [scope_row(t, r, w) for t, r, w in rows]
    return "\n".join(out) + "\n"


def _split_sections(body: str, head_re: "re.Pattern[str]") -> tuple[str, str, str] | None:
    m = head_re.search(body)
    if not m:
        return None
    nxt = re.compile(r"^##[ \t]+\S", re.MULTILINE).search(body, m.end())
    end = nxt.start() if nxt else len(body)
    return body[:m.start()], body[m.start():end], body[end:]


def normalize_scope_section(body: str) -> str:
    """Make the closing 'does not cover' section read as scope, with a reason and a pointer for every item, and put it LAST.

    * the heading becomes "Scope and Further Reading";
    * a table that already has a reason column is kept as the model wrote it;
    * plain bullets or sentences are turned into rows (reason and pointer chosen from the wording);
    * the section is moved to the end of the page, after the generated 'How this page connects' section.
    """
    parts = _split_sections(body, _SCOPE_HEAD_RE)
    if not parts:
        return body
    before, section, after = parts
    content = section.split("\n", 1)[1] if "\n" in section else ""
    has_table = any(ln.lstrip().startswith("|") and re.search(r"why|reason", ln, re.I) for ln in content.split("\n"))
    if has_table:
        table = "\n".join(ln for ln in content.split("\n") if ln.strip())
        new = f"## {SCOPE_HEADING}\n\n{SCOPE_INTRO}\n\n{table}\n"
    else:
        items: list[str] = []
        for ln in content.split("\n"):
            st = ln.strip()
            if not st:
                continue
            st = re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", st)
            if re.match(r"^(this|the page|the following)\b.*:$", st, re.I):
                continue
            items += [x.strip() for x in re.split(r"(?<=[.!?])\s+(?=[A-Z])", st) if x.strip()]
        items = [i for i in items if len(i) > 12 and not re.match(r"^(none|nothing)\b", i, re.I)]
        new = build_scope_section([(i, None, None) for i in items])
    rest = (before.rstrip() + "\n\n" + after.lstrip()).strip("\n")
    return rest + ("\n\n" + new if new else "\n")


def move_scope_section_last(mdx: str) -> str:
    """Move an existing 'Scope and Further Reading' section to the end (after the generated connections section)."""
    parts = _split_sections(mdx, _SCOPE_HEAD_RE)
    if not parts:
        return mdx
    before, section, after = parts
    return (before.rstrip() + "\n\n" + after.strip("\n")).rstrip() + "\n\n" + section.strip("\n") + "\n"




# --------------------------------------------------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------------------------------------------------
def _cell(text: Any) -> str:
    return str(text).replace("|", "\\|").replace("{", "&#123;").replace("}", "&#125;").replace("<", "&lt;").replace("\n", " ")


def _code(text: Any) -> str:
    """Text for an inline-code span inside a table cell (entities are not decoded in code, so only `|` is escaped)."""
    return str(text).replace("|", "\\|").replace("`", "'").replace("\n", " ")


def _short(text: Any, limit: int = 110) -> str:
    s = str(text)
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _label(text: Any, limit: int = 46) -> str:
    s = str(text).replace('"', "'").replace("\n", " ")
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _nid(prefix: str, i: int) -> str:
    return f"{prefix}{i}"


def rel_link(from_page: str, to_page: str) -> str:
    """Relative Docusaurus link between two page paths given relative to the technical root (e.g. 'modules/common/x.mdx')."""
    start = posixpath.dirname(from_page) or "."
    rel = posixpath.relpath(to_page, start)
    return rel if rel.startswith(".") else f"./{rel}"


_PLATFORM_SEGMENTS = ("headless-", "object-admin", "search-experiences", "jsonws", "portal-workflow")
_ENDPOINT_RE = re.compile(r"/o/([A-Za-z0-9_.\-]+)(/[^\s'\"`?]*)?")


def _walk_endpoints(obj: Any, out: list[dict[str, str]]) -> None:
    if isinstance(obj, dict):
        ep = obj.get("endpoint")
        if isinstance(ep, str) and ep.strip():
            out.append({"method": str(obj.get("method") or "GET").upper(), "endpoint": ep.strip()})
        for v in obj.values():
            _walk_endpoints(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _walk_endpoints(v, out)


_URL_IN_TEXT_RE = re.compile(r"(?:(GET|POST|PUT|PATCH|DELETE)\s+)?([^\s'\"`<>(){}]*?/o/[A-Za-z0-9_.\-]+(?:/[^\s'\"`<>()?]*)?)")


def _walk_url_strings(obj: Any, out: list[dict[str, str]]) -> None:
    """URLs written inside ordinary strings (not only in fields named `endpoint`), e.g. "GET /o/<baseURI>/v1.0/..."."""
    if isinstance(obj, str):
        if "/o/" in obj:
            for m in _URL_IN_TEXT_RE.finditer(obj):
                out.append({"method": (m.group(1) or "ANY").upper(), "endpoint": m.group(2)})
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if k not in ("connections", "links"):          # these are built from the endpoints, not sources of them
                _walk_url_strings(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _walk_url_strings(v, out)


def collect_endpoints(payload: dict[str, Any], limit: int = 40) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    _walk_endpoints(payload, found)
    scanned: list[dict[str, str]] = []
    _walk_url_strings(payload, scanned)
    for e in scanned:       # add a URL found in text only when no endpoint field already holds it
        if not any(e["endpoint"] in f["endpoint"] or f["endpoint"] in e["endpoint"] for f in found):
            found.append(e)
    seen: set[tuple[str, str]] = set()
    uniq: list[dict[str, str]] = []
    for e in found:
        if e["method"] == "METHOD" or e["endpoint"] in ("url", "endpoint"):
            e = {**e, "method": "ANY" if e["method"] == "METHOD" else e["method"], "endpoint": "(dynamic)" if e["endpoint"] in ("url", "endpoint") else e["endpoint"]}
        key = (e["method"], e["endpoint"])
        if key not in seen:
            seen.add(key)
            uniq.append(e)
    return uniq[:limit]


# --------------------------------------------------------------------------------------------------------------------
# 2. Relationship graph
# --------------------------------------------------------------------------------------------------------------------
class TechGraph:
    """Resolves relationships between technical pages. Page paths are relative to the technical root."""

    def __init__(self, registry: list[tuple[str, str]], mod_items: list[dict[str, Any]],
                 base_uris: dict[str, str] | None = None):
        # registry: (moduleName, modulePath) for EVERY module in the analysis, documented or not
        self.registry = [(n, p.strip("/")) for n, p in registry if n and p]
        # REST base URI (e.g. "/nl-govcon-notification-rest") -> name of the module that declares it, longest first
        by_name = dict(self.registry)
        self.base_uris = sorted(
            ((b.strip("/"), (n, by_name[n])) for b, n in (base_uris or {}).items() if b and n in by_name),
            key=lambda t: -len(t[0]))
        self.mod_by_path = {str(it["module"]).strip("/"): it for it in mod_items}
        self.mod_page = {k: f"modules/{it['path']}.mdx" for k, it in self.mod_by_path.items()}

    def page_for_module_path(self, path: str) -> tuple[str, str] | None:
        """(module path, page) of the documented module that contains `path`."""
        path = path.strip("/")
        best = None
        for mp in self.mod_by_path:
            if path == mp or path.startswith(mp + "/"):
                if best is None or len(mp) > len(best):
                    best = mp
        return (best, self.mod_page[best]) if best else None

    def resolve_endpoint(self, endpoint: str) -> dict[str, str]:
        """Classify an endpoint: documented module, known-but-undocumented module, platform API, external, unresolved."""
        m = _ENDPOINT_RE.search(endpoint)
        if not m:
            if "/" not in endpoint:
                return {"kind": "dynamic", "name": "endpoint built at runtime"}
            if "/api/" in endpoint or endpoint.startswith(("http", "${")):
                return {"kind": "external", "name": "external service"}
            return {"kind": "unresolved", "name": "unresolved"}
        seg = m.group(1)
        full = (seg + (m.group(2) or "")).strip("/")
        if seg == "c":
            obj = (m.group(2) or "").strip("/").split("/")[0]
            return {"kind": "platform", "name": f"objects API: {obj}" if obj else "objects API"}
        if any(seg.startswith(p) or seg == p for p in _PLATFORM_SEGMENTS):
            return {"kind": "platform", "name": seg}
        hit = None
        # best join key: the REST base URI declared in the module's own REST configuration
        for base, found in self.base_uris:
            if full == base or full.startswith(base + "/"):
                hit = found
                break
        for name, path in ([] if hit else self.registry):
            parts = path.split("/")
            if seg == name or seg in parts or name.startswith(seg + "-"):
                hit = (name, path)
                break
        if not hit:
            return {"kind": "unresolved", "name": seg}
        doc = self.page_for_module_path(hit[1])
        if doc:
            return {"kind": "module", "name": doc[0].rsplit("/", 1)[-1], "module": doc[0], "page": doc[1]}
        return {"kind": "known", "name": hit[0], "path": hit[1]}


def _unit_page(section: str, rel_dir: list[str], slug: str) -> str:
    return "/".join([section, *rel_dir, f"{slug}.mdx"])


def annotate_connections(
    *,
    mod_items: list[dict[str, Any]],
    cx_items: list[dict[str, Any]],
    frag_specs: list[dict[str, Any]],
    registry: list[tuple[str, str]],
    frag_dirs: set[tuple[str, ...]] | None = None,
    base_uris: dict[str, str] | None = None,
    ce_served: dict[str, dict[str, str]] | None = None,
) -> None:
    """Add `connections` and `links` (model-facing, verified relative links) to every item payload, in place."""
    graph = TechGraph(registry, mod_items, base_uris)
    # consumers per documented module: [(label, page)]
    consumers: dict[str, list[dict[str, str]]] = {}
    frag_dirs = frag_dirs or set()

    def _endpoint_rows(payload: dict[str, Any], page: str) -> list[dict[str, str]]:
        rows = []
        found = collect_endpoints(payload)
        # The compacted page data can omit URLs that the raw analysis has. For a client extension, the raw analysis
        # says which REST base URIs it calls; add the ones not already listed (the path after the base stays unknown).
        name = str(payload.get("extensionName") or payload.get("title") or "")
        for base in (ce_served or {}).get(name, {}):
            if not any(f"/o{base}" in e["endpoint"] for e in found):
                found.append({"method": "ANY", "endpoint": f"/o{base}/…"})
        for e in found:
            r = graph.resolve_endpoint(e["endpoint"])
            row = {"method": e["method"], "endpoint": e["endpoint"], "kind": r["kind"], "servedBy": r.get("name", "")}
            if r["kind"] == "module":
                row["target"] = rel_link(page, r["page"])
                row["_modpage"] = r["page"]
                row["_module"] = r["module"]
            elif r["kind"] == "known":
                row["path"] = r["path"]
            rows.append(row)
        return rows

    # frontend units first, so module pages can list their consumers
    frontend: list[tuple[str, str, dict[str, Any], list[str]]] = []   # (page, title, payload, sibling pages)
    cx_pages = {id(it): _unit_page("client-extensions", it["relDir"], it["slug"]) for it in cx_items}
    for it in cx_items:
        page = cx_pages[id(it)]
        sibs = [cx_pages[id(o)] for o in cx_items if o is not it and o["relDir"] == it["relDir"]]
        frontend.append((page, it["title"], it, sibs))
    llm_frags = [s for s in frag_specs if s.get("kind") in ("llm", "static")]
    frag_pages = {id(s): _unit_page("fragments", s["relDir"], s["slug"]) for s in llm_frags}

    def _frag_container(s: dict[str, Any]) -> dict[str, Any]:
        return s["payload"] if s.get("kind") == "llm" else s      # static pages keep their data on the spec itself

    def _frag_key(s: dict[str, Any]) -> str:
        c = _frag_container(s)
        return re.sub(r"[^a-z0-9]", "", str(c.get("fragment") or s.get("name") or s.get("title") or "").lower())

    def _frag_group(s: dict[str, Any]) -> str:
        c = _frag_container(s)
        return str(c.get("collection") or s.get("group") or (s["relDir"][0] if s["relDir"] else ""))

    copies_by_key: dict[str, list[dict[str, Any]]] = {}
    for s in llm_frags:
        copies_by_key.setdefault(_frag_key(s), []).append(s)
    frag_copies: dict[str, list[dict[str, str]]] = {}
    for s in llm_frags:
        page = frag_pages[id(s)]
        others = [o for o in copies_by_key.get(_frag_key(s), []) if o is not s and frag_pages[id(o)] != page]
        frag_copies[page] = [
            {"name": f"{o['title']} ({_frag_group(o)})", "target": rel_link(page, frag_pages[id(o)])} for o in others[:8]
        ]
    for s in llm_frags:
        page = frag_pages[id(s)]
        sibs = [frag_pages[id(o)] for o in llm_frags if o is not s and o["relDir"] == s["relDir"]]
        frontend.append((page, s["title"], _frag_container(s), sibs))

    ep_rows_by_page: dict[str, list[dict[str, str]]] = {}
    for page, title, pl, _sibs in frontend:
        rows = _endpoint_rows(pl, page)
        ep_rows_by_page[page] = rows
        for r in rows:
            if r.get("_modpage"):
                consumers.setdefault(r["_module"], [])
                if not any(c["page"] == page for c in consumers[r["_module"]]):
                    consumers[r["_module"]].append({"name": title, "page": page})

    def _clean(rows: list[dict[str, str]]) -> list[dict[str, str]]:
        return [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows]

    all_titles = {**{p: t for p, t, _, _ in frontend}, **{graph.mod_page[k]: it["title"] for k, it in graph.mod_by_path.items()}}

    def _links(page: str, conn: dict[str, Any]) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        for key in ("dependsOn", "usedBy", "siblings", "calledBy", "copies"):
            for x in conn.get(key) or []:
                if x.get("target"):
                    out.append({"label": x["name"], "target": x["target"]})
        for r in conn.get("callsEndpoints") or []:
            if r.get("target"):
                out.append({"label": r["servedBy"], "target": r["target"]})
        if conn.get("section"):
            out.append({"label": conn["section"]["name"], "target": conn["section"]["target"]})
        seen: set[str] = set()
        uniq = []
        for l in out:
            if l["target"] not in seen:
                seen.add(l["target"])
                uniq.append(l)
        return uniq

    # modules
    for it in mod_items:
        page = graph.mod_page[str(it["module"]).strip("/")]
        conn: dict[str, Any] = {"kind": "module"}
        conn["dependsOn"] = [
            {"name": d.rsplit("/", 1)[-1], "target": rel_link(page, graph.mod_page[d]) if d in graph.mod_page else "",
             "why": "uses packages this module defines"}
            for d in (it.get("dependsOn") or [])
        ]
        used = [{"name": u.rsplit("/", 1)[-1], "target": rel_link(page, graph.mod_page[u]) if u in graph.mod_page else "",
                 "why": "uses packages this module defines"} for u in (it.get("usedBy") or [])]
        conn["usedBy"] = used
        conn["calledBy"] = [{"name": c["name"], "target": rel_link(page, c["page"]),
                             "why": "calls an endpoint this module serves"}
                            for c in consumers.get(str(it["module"]).strip("/"), [])[:25]]
        conn["siblings"] = [{"name": o["title"], "target": rel_link(page, graph.mod_page[str(o["module"]).strip("/")])}
                            for o in mod_items if o is not it and o["relDir"] == it["relDir"]][:10]
        conn["section"] = {"name": "Modules directory", "target": rel_link(page, "modules/index.mdx")}
        it["connections"] = {k: v for k, v in conn.items() if v}
        it["links"] = _links(page, it["connections"])

    # client extensions + fragments
    for page, title, pl, sibs in frontend:
        is_cx = page.startswith("client-extensions/")
        conn = {"kind": "client-extension" if is_cx else "fragment"}
        conn["callsEndpoints"] = _clean(ep_rows_by_page[page])
        conn["siblings"] = [{"name": all_titles[s], "target": rel_link(page, s)} for s in sibs[:10]]
        if not is_cx and frag_copies.get(page):
            conn["copies"] = frag_copies[page]
        if is_cx:
            conn["section"] = {"name": "Client Extensions directory", "target": rel_link(page, "client-extensions/index.mdx")}
        else:
            conn["section"] = {"name": "Fragments directory", "target": rel_link(page, "fragments/index.mdx")}
        pl["connections"] = {k: v for k, v in conn.items() if v}
        pl["links"] = _links(page, pl["connections"])


def link_table_targets(payload: dict[str, Any]) -> set[str]:
    return {str(l.get("target")) for l in (payload.get("links") or []) if isinstance(l, dict) and l.get("target")}


# --------------------------------------------------------------------------------------------------------------------
# 3. "How this page connects" section
# --------------------------------------------------------------------------------------------------------------------
_KIND_NOUN = {"module": "module", "client-extension": "client extension", "fragment": "fragment"}


def render_connections_section(title: str, payload: dict[str, Any]) -> str:
    conn = payload.get("connections")
    if not isinstance(conn, dict):
        return ""
    kind = conn.get("kind", "module")
    noun = _KIND_NOUN.get(kind, "unit")
    depends = conn.get("dependsOn") or []
    used = conn.get("usedBy") or []
    called_by = conn.get("calledBy") or []
    calls = conn.get("callsEndpoints") or []
    sibs = conn.get("siblings") or []
    copies = conn.get("copies") or []
    if not (depends or used or called_by or calls or sibs or copies):
        return ""
    # calls whose URL is built at runtime (or cannot be matched) are summarised, not listed one by one
    matched_calls = [r for r in calls if r.get("kind") in ("module", "known", "platform", "external")]
    unmatched_calls = [r for r in calls if r.get("kind") not in ("module", "known", "platform", "external")]

    lines: list[str] = ["", "## How this page connects", ""]
    lines.append(
        f"This section shows where this {noun} sits in the wider system: what it relies on, what relies on it, "
        "and which pages describe its neighbours. Each name links to that page."
    )
    lines.append("")

    # ---- diagram ---------------------------------------------------------------------------------------------
    d: list[str] = [f'S["{_label(title)}"]:::subject']
    n = 0

    def add_nodes(items: list[dict[str, Any]], arrow_to_subject: bool, label: str, cls: str = "soft", cap: int = 8) -> None:
        nonlocal n
        for x in items[:cap]:
            n += 1
            nid = _nid("N", n)
            d.append(f'{nid}["{_label(x["name"])}"]:::{cls}')
            d.append(f"{nid} -->|{label}| S" if arrow_to_subject else f"S -->|{label}| {nid}")
        if len(items) > cap:
            n += 1
            nid = _nid("N", n)
            d.append(f'{nid}["+ {len(items) - cap} more"]:::ext')
            d.append(f"{nid} -.-> S" if arrow_to_subject else f"S -.-> {nid}")

    add_nodes(used, True, "uses")
    add_nodes(called_by, True, "calls")
    add_nodes(depends, False, "uses")
    if calls:
        by_target: dict[str, dict[str, Any]] = {}
        for r in matched_calls:
            key = r.get("servedBy") or "unresolved"
            slot = by_target.setdefault(key, {"name": key, "kind": r.get("kind"), "count": 0})
            slot["count"] += 1
        if unmatched_calls:
            by_target["~unmatched"] = {"name": "URLs built at runtime", "kind": "dynamic", "count": len(unmatched_calls)}
        order = sorted(by_target.values(), key=lambda x: (x["kind"] != "module", -x["count"], x["name"]))
        for x in order[:10]:
            n += 1
            nid = _nid("E", n)
            cls = "soft" if x["kind"] == "module" else "ext"
            tag = {"module": "", "known": " (module, no page)", "platform": " (platform API)",
                   "external": "", "dynamic": "", "unresolved": " (not resolved)"}.get(x["kind"], "")
            d.append(f'{nid}["{_label(x["name"] + tag)}"]:::{cls}')
            d.append(f'S -->|"{x["count"]} call{"s" if x["count"] != 1 else ""}"| {nid}')
    if len(d) > 1:
        lines += [themed_flowchart(d, "LR"), ""]

    # ---- tables ----------------------------------------------------------------------------------------------
    def link(x: dict[str, Any]) -> str:
        return f"[{_cell(x['name'])}]({x['target']})" if x.get("target") else f"`{_code(x['name'])}`"

    if depends or used or called_by:
        lines += ["### Relationships", "", "| Direction | Page | Why |", "| :--- | :--- | :--- |"]
        for x in depends:
            lines.append(f"| This {noun} relies on | {link(x)} | {_cell(x.get('why', ''))}" + (" |" if x.get("target") else " (no page in this documentation) |"))
        for x in used:
            lines.append(f"| Relied on by | {link(x)} | {_cell(x.get('why', ''))}" + (" |" if x.get("target") else " (no page in this documentation) |"))
        for x in called_by:
            lines.append(f"| Called by | {link(x)} | {_cell(x.get('why', ''))} |")
        lines.append("")

    if calls:
        lines += ["### Backend calls and who serves them", "",
                  "| Method | Endpoint | Served by |", "| :--- | :--- | :--- |"]
        for r in matched_calls[:30]:
            kind_ = r.get("kind")
            if r.get("target"):
                served = f"[{_cell(r['servedBy'])}]({r['target']})"
            elif kind_ == "known":
                served = f"`{_code(r['servedBy'])}` module (`{_code(r.get('path', ''))}`), no page in this documentation"
            elif kind_ == "platform":
                served = f"Platform API (`{_code(r['servedBy'])}`)"
            elif kind_ == "external":
                served = "External service (host configured at runtime)"
            elif kind_ == "dynamic":
                served = "The URL is built at runtime, so the target cannot be read from the code"
            else:
                served = "Not matched to a documented module"
            lines.append(f"| `{_code(r['method'])}` | `{_code(_short(r['endpoint']))}` | {served} |")
        if len(matched_calls) > 30:
            lines.append(f"| … | {len(matched_calls) - 30} more endpoints | |")
        if unmatched_calls:
            n_ = len(unmatched_calls)
            lines.append(
                f"| — | {n_} further call{'s' if n_ != 1 else ''} whose URL is assembled at runtime | "
                "Decided at runtime by configuration or code, so it cannot be read from the source |"
            )
        lines.append("")

    nav = [f"[{_cell(x['name'])}]({x['target']})" for x in sibs if x.get("target")]
    cp = [f"[{_cell(x['name'])}]({x['target']})" for x in copies if x.get("target")]
    sect = conn.get("section")
    if nav or sect or cp:
        lines += ["### Related pages", ""]
        if cp:
            lines.append("A fragment with the same name also exists in: " + ", ".join(cp) +
                         ". Their contents may differ, so check each one before assuming they are the same.")
            lines.append("")
        if nav:
            lines.append("Other pages in the same group: " + ", ".join(nav) + ".")
            lines.append("")
        if sect:
            lines.append(f"Back to the [{_cell(sect['name'])}]({sect['target']}).")
            lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------------------------------------------------
# 4. Finalisation of a generated technical page
# --------------------------------------------------------------------------------------------------------------------
_FM_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)
_GENERIC_DESC_RE = re.compile(r"^(documentation for|mock )", re.IGNORECASE)
_LINK_RE = re.compile(r"(?<!!)\[([^\]]+)\]\(([^)\s]+)\)")


def _first_sentence(body: str) -> str:
    for block in re.split(r"\n\s*\n", body):
        b = block.strip()
        if not b or b.startswith(("#", "```", "|", ":::", "import ", "-", "*", "1.", "<", "description:")):
            continue
        b = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", b)
        b = re.sub(r"[`*_]", "", b).replace("\n", " ")
        m = re.match(r"(.{40,220}?[.!?])(\s|$)", b)
        s = (m.group(1) if m else b[:200]).strip()
        return s
    return ""


def _unquote(value: str) -> str:
    v = value.strip()
    if v.startswith('"') and v.endswith('"') and len(v) >= 2:
        try:
            return str(json.loads(v)).strip()
        except ValueError:
            return v[1:-1].replace('\\"', '"').strip()
    if v.startswith("'") and v.endswith("'") and len(v) >= 2:
        return v[1:-1].strip()
    return v


def _clean_desc(value: str) -> str:
    """Unwrap `description: "description: \"...\""` style nesting."""
    cur = _unquote(value)
    for _ in range(3):
        if cur.lower().startswith("description:"):
            cur = _unquote(cur[len("description:"):])
        else:
            break
    return cur.strip()


_LEAK_FENCE_RE = re.compile(r"^\s*```ya?ml[ \t]*\r?\n(.*?)\r?\n```[ \t]*\r?\n?", re.DOTALL)
_LEAK_DASH_RE = re.compile(r"^\s*---[ \t]*\r?\n((?:description:.*\r?\n?)+)---[ \t]*\r?\n?")
_LEAK_LINE_RE = re.compile(r"^[ \t]*description:[ \t]*(.+?)[ \t]*$\r?\n?", re.MULTILINE)


def _extract_leaked_description(body: str) -> tuple[str, str]:
    """Remove a `description:` the model wrote into the body (bare line, ```yaml block or second --- block).

    Only the text above the first `## ` heading is examined. Returns (clean body, description text or "").
    """
    idx = body.find("\n## ")
    head, rest = (body, "") if idx < 0 else (body[: idx + 1], body[idx + 1:])
    found = ""
    for rx in (_LEAK_DASH_RE, _LEAK_FENCE_RE):
        m = rx.match(head)
        if m and "description:" in m.group(1):
            lm = _LEAK_LINE_RE.search(m.group(1))
            found = found or (_clean_desc(lm.group(1)) if lm else "")
            head = head[m.end():]
    for lm in list(_LEAK_LINE_RE.finditer(head)):
        found = found or _clean_desc(lm.group(1))
    head = _LEAK_LINE_RE.sub("", head)
    return (head + rest).lstrip("\n"), found



# --------------------------------------------------------------------------------------------------------------------
# Markdown repairs for model output
# --------------------------------------------------------------------------------------------------------------------
_PAYLOAD_KEYS_RE = re.compile(r'"(?:dependsOn|usedBy|calledBy|callsEndpoints|siblings|connections)"')
_JSON_FENCE_RE = re.compile(r"```(?:json|jsonc|yaml|yml)[ \t]*\r?\n(.*?)\r?\n```[ \t]*\r?\n?", re.DOTALL | re.IGNORECASE)
_DELIM_CELL_RE = re.compile(r"^:?[-_=\s]{2,}:?$")


def strip_payload_json(body: str) -> str:
    """Remove code blocks in which the model printed the data fields it was given (dependsOn, usedBy, ...)."""
    return _JSON_FENCE_RE.sub(lambda m: "" if _PAYLOAD_KEYS_RE.search(m.group(1)) else m.group(0), body)


def _split_pipes(text: str) -> list[str]:
    """Split on `|` that are not escaped and not inside a backtick span."""
    cells, cur, tick, i = [], [], False, 0
    while i < len(text):
        ch = text[i]
        if ch == "`":
            tick = not tick
        if ch == "\\" and i + 1 < len(text) and text[i + 1] == "|":
            cur.append("\\|")
            i += 2
            continue
        if ch == "|" and not tick:
            cells.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    cells.append("".join(cur).strip())
    return cells


def _is_delimiter_row(cells: list[str]) -> bool:
    return bool(cells) and all(_DELIM_CELL_RE.match(c or "") for c in cells)


def _table_from_rows(rows: list[list[str]]) -> str | None:
    if len(rows) < 2:
        return None
    n = len(rows[0])
    if n < 2:
        return None
    data = [r for i, r in enumerate(rows[1:], 1) if not (i == 1 and _is_delimiter_row(r))]
    if any(len(r) != n for r in data):
        return None
    esc = lambda cell: re.sub(r"(?<!\\)\|", r"\\|", cell)       # a `|` inside a cell (e.g. in a code span) must be escaped
    out = ["| " + " | ".join(esc(c) for c in rows[0]) + " |", "| " + " | ".join(":---" for _ in range(n)) + " |"]
    out += ["| " + " | ".join(esc(c) for c in r) + " |" for r in data]
    return "\n".join(out)


_VALID_DELIM_LINE_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")


def rebuild_tables(body: str) -> str:
    """Rebuild tables that did not render: rows run together in one paragraph, or an invalid separator row."""
    out: list[str] = []
    block: list[str] = []
    in_fence = False

    def flush() -> None:
        nonlocal block
        if not block:
            return
        # a table glued to the paragraph above it: separate it
        first = next((i for i, l in enumerate(block) if l.lstrip().startswith("|") and l.count("|") >= 3), None)
        if first is not None and first > 0:
            out.extend(block[:first] + [""])
            block = block[first:]
        if block and block[0].lstrip().startswith("|") and block[0].count("|") >= 3:
            valid = (len(block) >= 2 and _VALID_DELIM_LINE_RE.match(block[1]) is not None
                     and all(l.lstrip().startswith("|") for l in block)
                     and len({l.count("|") - l.count("\\|") for l in block}) == 1)
            if not valid:
                rows: list[list[str]] | None = None
                if len(block) >= 2 and all(l.lstrip().startswith("|") for l in block):      # one row per line
                    rows = [[c for c in _split_pipes(l.strip())[1:-1]] for l in block]
                if rows is None or _table_from_rows(rows) is None:                         # everything on one line
                    toks = _split_pipes(" ".join(l.strip() for l in block))
                    toks = toks[1:-1] if len(toks) > 2 and toks[0] == "" and toks[-1] == "" else toks
                    n = toks.index("") if "" in toks else 0
                    rows = []
                    idx = 0
                    while n >= 2 and idx < len(toks):
                        row = toks[idx: idx + n]
                        if len(row) < n:
                            rows = None
                            break
                        rows.append(row)
                        idx += n
                        if idx < len(toks):
                            if toks[idx] != "":
                                rows = None
                                break
                            idx += 1
                table = _table_from_rows(rows) if rows else None
                if table:
                    out.extend(table.split("\n"))
                    block = []
                    return
        out.extend(block)
        block = []

    for line in body.split("\n"):
        if line.lstrip().startswith("```"):
            flush() if not in_fence else None
            in_fence = not in_fence
            out.append(line)
            continue
        if in_fence:
            out.append(line)
            continue
        if line.strip() == "":
            flush()
            out.append(line)
        else:
            block.append(line)
    flush()
    return "\n".join(out)

def _fix_links(body: str, allowed: set[str], by_label: dict[str, str]) -> str:
    """Drop invented internal links (render the label as plain text); keep verified ones, https and anchors."""
    def _r(m: re.Match[str]) -> str:
        lbl, href = m.group(1), m.group(2)
        if href.startswith(("http://", "https://", "mailto:", "#")) or href in allowed:
            return m.group(0)
        tgt = by_label.get(lbl.strip().lower())
        if tgt:
            return f"[{lbl}]({tgt})"
        stem = os.path.basename(href.split("#", 1)[0])
        for a in allowed:
            if os.path.basename(a) == stem and stem:
                return f"[{lbl}]({a})"
        return lbl
    return _LINK_RE.sub(_r, body)


_VALID_SPAN_RE = re.compile(r"`[^`\n]+`")


def repair_nested_code_cells(body: str) -> str:
    """Fix table cells where the model nested backticks (`a + `/path`` ), which renders as broken code.

    A cell is repaired only when stray backticks remain after every well-formed code span is removed. The backticks
    are dropped and the cell becomes one code span, so braces and angle brackets stay safe in MDX.
    """
    out: list[str] = []
    for line in body.split("\n"):
        if line.startswith("|") and line.count("`") >= 3:
            cells = re.split(r"(?<!\\)\|", line)
            for i, cell in enumerate(cells):
                if "`" in cell and "`" in _VALID_SPAN_RE.sub("", cell):
                    text = cell.replace("`", "").replace("\\{", "{").replace("\\}", "}").strip()
                    cells[i] = f" `{text}` " if text else cell
            line = "|".join(cells)
        out.append(line)
    return "\n".join(out)


def finalize_technical_mdx(mdx: str, title: str, payload: dict[str, Any], facts: dict[str, Any] | None = None,
                           reference_mdx: str = "") -> str:
    """Clean a generated technical page: move leaked descriptions, repair and theme diagrams, verify links,
    append the connections section."""
    fm = _FM_RE.match(mdx)
    head, body = (mdx[: fm.end()], mdx[fm.end():]) if fm else ("", mdx)

    body, leaked = _extract_leaked_description(body)
    body = strip_payload_json(body)
    body = rebuild_tables(body)
    body = repair_nested_code_cells(body)
    if fm:
        m = re.search(r"^description:\s*(.+)$", fm.group(1), re.MULTILINE)
        cur = _clean_desc(m.group(1)) if m else ""
        if not cur or _GENERIC_DESC_RE.match(cur):
            cur = leaked or _first_sentence(body)
        if cur:
            line = "description: " + json.dumps(cur, ensure_ascii=False)
            if m:
                head = re.sub(r"^description:.*$", lambda _m: line, head, count=1, flags=re.MULTILINE)
            else:
                head = head.rstrip()[:-3].rstrip() + "\n" + line + "\n---\n"

    if payload.get("links") is not None:
        allowed = link_table_targets(payload)
        by_label = {str(l["label"]).strip().lower(): str(l["target"]) for l in payload["links"] if l.get("label") and l.get("target")}
        allowed |= {str(t) for t in (payload.get("_static_targets") or [])}
        body = _fix_links(body, allowed, by_label)

    # diagrams the MODEL wrote: repair, remove its own colours, ground ER diagrams in this page's data, theme
    try:
        evidence = _norm_key(json.dumps(payload, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        evidence = None
    # drop arrows that no data supports (module / package / client-extension relations, and class-to-class arrows
    # on a module page); the page's own class data is the evidence for the latter
    page_classes = {str(c.get("className")): json.dumps(c, ensure_ascii=False, default=str)
                    for c in (payload.get("classes") or []) if isinstance(c, dict) and c.get("className")}
    body, removed_edges = guard_flowchart_edges(body, facts, page_classes,
                                                strict_groups=str(payload.get("category") or "") == "modules-detail")
    if removed_edges:
        logger.info("technical page %s: removed %d arrow(s) the data does not support: %s", title, len(removed_edges),
                    "; ".join(removed_edges[:8]))
    body = theme_mermaid_blocks(body, sanitize=True, evidence=evidence)

    # the closing "does not cover" section: reasons and pointers instead of a bare list of gaps
    body = normalize_scope_section(body)

    # generated tables (facts extracted in code, never written by the model), then the connections section
    if reference_mdx:
        body = body.rstrip() + "\n\n" + reference_mdx.strip() + "\n"
    # generated section last: it carries its own theme and styling, which must not be stripped
    extra = render_connections_section(title, payload)
    if extra:
        body = body.rstrip() + "\n" + extra
    body = move_scope_section_last(body)
    if stray_diagram_fences(body):
        logger.warning("technical page %s still has a diagram fence that is not ```mermaid", title)
    return head + body.rstrip() + "\n"


# --------------------------------------------------------------------------------------------------------------------
# 5. Static fragment pages (fragments with no analysed code): explanation from the hierarchy metadata only
# --------------------------------------------------------------------------------------------------------------------
_FILE_ROLES = (
    (".html", "Markup (HTML)"), (".css", "Styles (CSS)"), (".scss", "Styles (SCSS)"), (".js", "Script (JavaScript)"),
    (".ts", "Script (TypeScript)"), (".json", "Data or settings (JSON)"), (".png", "Image"), (".jpg", "Image"), (".svg", "Image"),
)


def _file_role(name: str) -> str:
    low = name.lower()
    if low == "fragment.json":
        return "Fragment descriptor (JSON), names the fragment and lists its files"
    if low == "configuration.json":
        return "Configuration definition (JSON), the settings the fragment exposes"
    for ext, role in _FILE_ROLES:
        if low.endswith(ext):
            return role
    return "Supporting file"


def static_fragment_description(spec: dict[str, Any]) -> str:
    title = str(spec.get("title") or spec.get("name") or "")
    kind = str(spec.get("type") or "fragment")
    group = str(spec.get("group") or "")
    n = len(spec.get("files") or [])
    where = f" in the {group} collection" if group else ""
    return f"{title} is a {kind} fragment{where}, made of {n} file{'s' if n != 1 else ''}; no function-level detail is available for it."


def build_static_fragment_body(spec: dict[str, Any]) -> str:
    """Honest explanation of a fragment that has no code records. Only metadata is used."""
    title = str(spec.get("title") or spec.get("name") or "")
    name = str(spec.get("name") or title)
    kind = str(spec.get("type") or "fragment")
    group = str(spec.get("group") or "")
    path = str(spec.get("path") or "")
    files = [str(f) for f in (spec.get("files") or [])]
    lows = [f.lower() for f in files]
    has_html = any(f.endswith(".html") for f in lows)
    has_css = any(f.endswith((".css", ".scss")) for f in lows)
    has_js = any(f.endswith((".js", ".ts")) for f in lows)
    has_cfg = "configuration.json" in lows

    parts = []
    if has_html:
        parts.append("markup")
    if has_css:
        parts.append("styles")
    if has_js:
        parts.append("a script")
    made = ""
    if parts:
        made = " It combines " + (", ".join(parts[:-1]) + (" and " if len(parts) > 1 else "") + parts[-1]) + (
            ", plus a descriptor" + (" and a configuration definition" if has_cfg else "") + " file." if "fragment.json" in lows else ".")

    lines = ["## What This Fragment Is", ""]
    where = f" in the `{_code(group)}` collection" if group else ""
    loc = f", stored at `{_code(path)}`" if path else ""
    lines.append(
        f"`{_code(name)}`" + (f" (shown as {_cell(title)})" if title != name else "") +
        f" is a {_cell(kind)} fragment{where}{loc}. A fragment is a reusable building block that is placed on pages of the host platform "
        f"and rendered in the browser.{made}"
    )
    lines.append("")
    if spec.get("hierarchyHasLogic"):
        lines.append(
            "This fragment's script contains logic, but no function-level detail (functions, state or backend calls) is available "
            "for it, so how it behaves at runtime is not described on this page."
        )
    else:
        lines.append(
            "No functions or backend API calls are recorded for this fragment's script. That suggests it is mostly markup and "
            "styling, but this is inferred from the absence of records, not from reading the code, so treat it as a hint rather than a fact."
        )
    lines.append("")

    # composition diagram
    d: list[str] = [f'C["{_label(group or "Fragments")}"]:::soft', f'F["{_label(title or name)}"]:::subject', "C -->|contains| F"]
    for i, f in enumerate(files[:8]):
        d.append(f'X{i}["{_label(f, 40)}"]:::ext')
        d.append(f"F -->|made of| X{i}")
    if len(files) > 8:
        d.append(f'XM["+ {len(files) - 8} more files"]:::ext')
        d.append("F -.-> XM")
    lines += ["## How It Is Put Together", "",
              "The diagram shows the collection this fragment belongs to and the files it is made of. File roles in the table are inferred from file names.",
              "", themed_flowchart(d, "LR"), ""]
    if files:
        lines += ["| File | Role (inferred from the name) |", "| :--- | :--- |"]
        lines += [f"| `{_code(f)}` | {_cell(_file_role(f))} |" for f in files]
        lines.append("")
    lines += build_scope_section([
        ("The content this fragment renders",
         "This page is built from the fragment's folder and file names only; its markup and script were not read.",
         "The fragment's own files, listed in the table above."),
        ("The settings this fragment exposes",
         "Settings are defined in the fragment's configuration file, which is data rather than code.",
         "The configuration file in the fragment's folder."),
        ("Any backend endpoints it calls",
         "No function-level detail is available for this fragment, so its network calls cannot be named.",
         "The fragment's script file, and the Client Extensions section of these docs."),
    ]).split("\n") + [""]
    return "\n".join(lines)