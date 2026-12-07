"""Deterministic simplification of model-written Mermaid flowcharts (no LLM, no colours).
 
Why this exists
---------------
A page diagram that has many nodes, or several unconnected `subgraph` blocks, is laid out very wide. Docusaurus then
scales it down to the page column and the text becomes unreadable. This module keeps every diagram small:
 
* a flowchart with more than MAX_NODES nodes is split into ONE overview (each group collapsed to a single box) plus ONE
  detail diagram per group (the group's own components, with dashed boxes for the neighbouring groups it talks to);
* a large diagram with no groups is split by connected component, or by layer when it is one big component;
* the direction (TD / LR) is flipped when the model's choice would make the diagram too wide.
 
Safety rule: whenever anything in the diagram cannot be parsed, the original diagram is returned untouched. This
module can make a diagram simpler, never broken.
 
Public API: `simplify_flowchart(code) -> list[(caption | None, code)]`.
"""
 
from __future__ import annotations
 
import os
import re
from dataclasses import dataclass, field
 
# The page viewer has an Enlarge button (pan and zoom) and a readable minimum size, so a diagram is only split when it
# is really large. Override with TECH_DIAGRAM_MAX_NODES.
MAX_NODES = int(os.getenv("TECH_DIAGRAM_MAX_NODES", "25") or 25)
# More than this many boxes side by side in one row makes a diagram too wide for the page column.
MAX_ACROSS = 4
# Marker caption: the piece is a ready-made Markdown table, not Mermaid code (the caller must not fence it).
TABLE_CAPTION = "\x00table"
# Never produce more than this many pieces from one diagram (overview included).
MAX_PIECES = 7
 
_HEADER_RE = re.compile(r"^\s*(?:flowchart|graph)\s*(TB|TD|BT|RL|LR)?\s*;?\s*$", re.IGNORECASE)
_SUBGRAPH_ID_RE = re.compile(r'^subgraph\s+(\w+)\s*\[\s*"?(.*?)"?\s*\]\s*$')
_SUBGRAPH_TITLE_RE = re.compile(r'^subgraph\s+"?(.*?)"?\s*$')
_DIRECTIVE_RE = re.compile(r"^(?:classDef|class|style|linkStyle|click)\s+[\w,.\-]+\s+\S", re.IGNORECASE)
_WORD_RE = re.compile(r"\w+")
_OP_TEXT_RE = re.compile(r"(?:--|-\.|==)\s+(.+?)\s+(-->|\.->|==>|---)")
_OP_RE = re.compile(r"<?(-{2,}>|-{3,}|={2,}>|={3,}|-\.+->|-\.+-)")
_LABEL_RE = re.compile(r"\s*\|([^|]*)\|")
 
# opener -> closer, longest openers first
_SHAPES = (("[[", "]]"), ("[(", ")]"), ("((", "))"), ("([", "])"), ("{{", "}}"), ("[/", "/]"), ("[\\", "\\]"),
           ("[", "]"), ("(", ")"), ("{", "}"), (">", "]"))
 
 
@dataclass
class _Edge:
    src: str
    dst: str
    op: str = "-->"
    label: str | None = None          # raw text exactly as it sat between the pipes, quotes included
 
 
@dataclass
class _Graph:
    direction: str = "TD"
    defn: dict[str, str] = field(default_factory=dict)         # node id -> text after the id, e.g. '["Realm"]' ('' if bare)
    order: list[str] = field(default_factory=list)             # node ids in order of first mention
    parent: dict[str, str | None] = field(default_factory=dict)     # node id -> innermost subgraph id
    sg_title: dict[str, str] = field(default_factory=dict)     # subgraph id -> title text (no quotes)
    sg_parent: dict[str, str | None] = field(default_factory=dict)  # subgraph id -> parent subgraph id
    children: dict[str | None, list[tuple[str, str]]] = field(default_factory=lambda: {None: []})
    edges: list[_Edge] = field(default_factory=list)
 
 
# ------------------------------------------------------------------------------------------------------------------
# Parsing
# ------------------------------------------------------------------------------------------------------------------
def _skip_ws(s: str, i: int) -> int:
    while i < len(s) and s[i] in " \t":
        i += 1
    return i
 
 
def _close_index(s: str, start: int, closer: str) -> int:
    """Index just after `closer`, skipping quoted text; -1 when it never closes."""
    i = start
    while i < len(s):
        if s[i] == '"':
            j = s.find('"', i + 1)
            if j < 0:
                return -1
            i = j + 1
            continue
        if s.startswith(closer, i):
            return i + len(closer)
        i += 1
    return -1
 
 
def _read_node(s: str, i: int) -> tuple[str, str, int] | None:
    m = _WORD_RE.match(s, i)
    if not m:
        return None
    nid, j = m.group(), m.end()
    defn = ""
    for opener, closer in _SHAPES:
        if s.startswith(opener, j):
            end = _close_index(s, j + len(opener), closer)
            if end < 0:
                return None
            defn, j = s[j:end], end
            break
    if s.startswith(":::", j):                      # a style class: dropped (the theme colours diagrams)
        cm = re.compile(r":::\w+").match(s, j)
        if not cm:
            return None
        j = cm.end()
    return nid, defn, j
 
 
def _read_op(s: str, i: int) -> tuple[str, str | None, int] | None:
    m = _OP_TEXT_RE.match(s, i)
    if m:
        op = {"-->": "-->", ".->": "-.->", "==>": "==>", "---": "---"}[m.group(2)]
        return op, m.group(1).strip(), m.end()
    m = _OP_RE.match(s, i)
    if not m:
        return None
    raw = m.group(1)
    if raw.endswith(">") and raw.startswith("="):
        op = "==>"
    elif raw.startswith("="):
        op = "==="
    elif raw.startswith("-.") and raw.endswith(">"):
        op = "-.->"
    elif raw.startswith("-."):
        op = "-.-"
    elif raw.endswith(">"):
        op = "-->"
    else:
        op = "---"
    j = m.end()
    lm = _LABEL_RE.match(s, j)
    if lm:
        return op, lm.group(1).strip(), lm.end()
    return op, None, j
 
 
def _register(g: _Graph, nid: str, defn: str, cur: str | None) -> None:
    if nid not in g.defn:
        g.defn[nid] = defn
        g.order.append(nid)
        g.parent[nid] = cur
        g.children.setdefault(cur, []).append(("n", nid))
    else:
        if defn and not g.defn[nid]:
            g.defn[nid] = defn
        if g.parent.get(nid) is None and cur is not None:
            # first mentioned outside any group, listed inside one later: Mermaid puts it in the group
            g.children[g.parent[nid]].remove(("n", nid))
            g.parent[nid] = cur
            g.children.setdefault(cur, []).append(("n", nid))
 
 
def _parse_statement(s: str, g: _Graph, cur: str | None) -> bool:
    i, n = 0, len(s)
    prev: list[str] | None = None
    pending: tuple[str, str | None] | None = None
    while True:
        group: list[str] = []
        while True:
            i = _skip_ws(s, i)
            node = _read_node(s, i)
            if node is None:
                return False
            nid, defn, i = node
            _register(g, nid, defn, cur)
            group.append(nid)
            i = _skip_ws(s, i)
            if i < n and s[i] == "&":
                i += 1
                continue
            break
        if prev is not None and pending is not None:
            for a in prev:
                for b in group:
                    g.edges.append(_Edge(a, b, pending[0], pending[1]))
        i = _skip_ws(s, i)
        while i < n and s[i] == ";":
            i = _skip_ws(s, i + 1)
        if i >= n:
            return True
        op = _read_op(s, i)
        if op is None:
            return False
        pending = (op[0], op[1])
        i = op[2]
        prev = group
 
 
def _parse(code: str) -> _Graph | None:
    lines = [ln for ln in code.split("\n")]
    idx = next((k for k, ln in enumerate(lines) if ln.strip() and not ln.strip().startswith("%%")), None)
    if idx is None:
        return None
    hm = _HEADER_RE.match(lines[idx])
    if not hm:
        return None
    g = _Graph(direction=(hm.group(1) or "TD").upper().replace("TB", "TD"))
    stack: list[str] = []
    sg_counter = 0
    for ln in lines[idx + 1:]:
        s = ln.strip()
        if not s or s.startswith("%%"):
            continue
        low = s.lower()
        if low.startswith("subgraph"):
            m = _SUBGRAPH_ID_RE.match(s)
            if m:
                sid, title = m.group(1), m.group(2)
            else:
                m2 = _SUBGRAPH_TITLE_RE.match(s)
                if not m2:
                    return None
                sg_counter += 1
                sid, title = f"SG{sg_counter}", m2.group(1)
            if sid in g.sg_title or sid in g.defn:
                return None                        # id clash: do not guess
            par = stack[-1] if stack else None
            g.sg_title[sid], g.sg_parent[sid] = title.strip(), par
            g.children.setdefault(par, []).append(("s", sid))
            g.children.setdefault(sid, [])
            stack.append(sid)
            continue
        if re.fullmatch(r"end\s*;?", low):
            if not stack:
                return None
            stack.pop()
            continue
        if low.startswith("direction "):
            continue
        if _DIRECTIVE_RE.match(s):
            return None
        if not _parse_statement(s, g, stack[-1] if stack else None):
            return None
    if stack or not g.order:
        return None
    # An arrow that points at a group (subgraph) id cannot be split safely and used to create a second box with the
    # same id (the group box read "REST" instead of "REST Resources"). Keep such diagrams exactly as written.
    if any(e.src in g.sg_title or e.dst in g.sg_title for e in g.edges) or any(sid in g.defn for sid in g.sg_title):
        return None
    return g
 
 
# ------------------------------------------------------------------------------------------------------------------
# Helpers on the parsed graph
# ------------------------------------------------------------------------------------------------------------------
def _plain_label(g: _Graph, nid: str) -> str:
    d = g.defn.get(nid, "")
    for opener, closer in _SHAPES:
        if d.startswith(opener) and d.endswith(closer):
            d = d[len(opener):len(d) - len(closer)]
            break
    d = d.strip().strip('"').strip()
    d = re.sub(r"<br\s*/?>", " ", d)
    return d or nid
 
 
def _clean_title(text: str) -> str:
    """Safe inside MDX prose and inside a quoted Mermaid label."""
    t = re.sub(r"[`*_{}<>|\[\]\"]", "", text).strip()
    return re.sub(r"\s+", " ", t) or "this group"
 
 
def _quote(text: str) -> str:
    return '"' + _clean_title(text) + '"'
 
 
def _subtree_nodes(g: _Graph, root: str | None) -> list[str]:
    out: list[str] = []
    for kind, ident in g.children.get(root, []):
        if kind == "n":
            out.append(ident)
        else:
            out += _subtree_nodes(g, ident)
    return out
 
 
def _unit_of(g: _Graph, nid: str, root: str | None) -> tuple[str, str]:
    """The direct child of `root` that contains node `nid`: ('n', id) or ('s', id)."""
    cur: str | None = g.parent.get(nid)
    child: tuple[str, str] = ("n", nid)
    while cur is not None and cur != root:
        child = ("s", cur)
        cur = g.sg_parent.get(cur)
    return child
 
 
def _layers(nodes: list[str], edges: list[tuple[str, str]]) -> dict[str, int]:
    """Longest-path layer of every node; cycles are tolerated (depth is capped)."""
    depth = {n: 0 for n in nodes}
    cap = len(nodes)
    for _ in range(cap):
        changed = False
        for a, b in edges:
            if a != b and depth[b] < depth[a] + 1 and depth[a] + 1 <= cap:
                depth[b] = depth[a] + 1
                changed = True
        if not changed:
            break
    return depth
 
 
def _pick_direction(nodes: list[str], edges: list[tuple[str, str]], model_dir: str) -> str:
    """Keep the model's direction unless it would put more than MAX_ACROSS boxes side by side."""
    if len(nodes) < 2:
        return "TD"
    depth = _layers(nodes, edges)
    per_layer: dict[int, int] = {}
    for n in nodes:
        per_layer[depth[n]] = per_layer.get(depth[n], 0) + 1
    widest, n_layers = max(per_layer.values()), len(per_layer)
    across = {"TD": widest, "LR": n_layers}
    mine = "LR" if model_dir in ("LR", "RL") else "TD"
    other = "TD" if mine == "LR" else "LR"
    if across[mine] > MAX_ACROSS and across[other] < across[mine]:
        return other
    return mine
 
 
# ------------------------------------------------------------------------------------------------------------------
# Emitting
# ------------------------------------------------------------------------------------------------------------------
def _edge_line(e: _Edge, a: str, b: str) -> str:
    lab = f"|{e.label}|" if e.label else ""
    return f"    {a} {e.op}{lab} {b}"
 
 
def _wrap_defn(defn: str, width: int = 22) -> str:
    """Break a long CamelCase name (no spaces) at word boundaries so a box stays narrow instead of being cut off."""
    m = re.match(r'^(\[\s*")([^"]+)("\s*\])$', defn or "")
    if not m or " " in m.group(2) or len(m.group(2)) <= width + 2:
        return defn
    parts = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "\x00", m.group(2)).split("\x00")
    lines, cur = [], ""
    for part in parts:
        if cur and len(cur) + len(part) > width:
            lines.append(cur)
            cur = part
        else:
            cur += part
    lines.append(cur)
    return m.group(1) + "<br/>".join(lines) + m.group(3)
 
 
def _emit(g: _Graph, root: str | None, include: set[str], edges: list[_Edge],
          extra_nodes: list[str], extra_edges: list[str], direction: str) -> str:
    out = [f"flowchart {direction}"]
    defined: set[str] = set()
 
    def walk(r: str | None, depth: int) -> None:
        pad = "    " * (depth + 1)
        for kind, ident in g.children.get(r, []):
            if kind == "n":
                if ident in include and ident not in defined:
                    defined.add(ident)
                    out.append(f"{pad}{ident}{_wrap_defn(g.defn.get(ident, ''))}")
            else:
                if any(n in include for n in _subtree_nodes(g, ident)):
                    out.append(f'{pad}subgraph {ident}["{_clean_title(g.sg_title[ident])}"]')
                    walk(ident, depth + 1)
                    out.append(f"{pad}end")
 
    walk(root, 0)
    out += [f"    {ln}" for ln in extra_nodes]
    for e in edges:
        out.append(_edge_line(e, e.src, e.dst))
    out += extra_edges
    return "\n".join(out)
 
 
def _unit_id(unit: tuple[str, str]) -> str:
    return unit[1]
 
 
def _unit_title(g: _Graph, unit: tuple[str, str]) -> str:
    return g.sg_title[unit[1]] if unit[0] == "s" else _plain_label(g, unit[1])
 
 
def _overview(g: _Graph, root: str | None, model_dir: str) -> tuple[str, int]:
    """One box per direct child of `root`; edges between boxes are merged."""
    units = [(k, i) for k, i in g.children.get(root, [])]
    uid = {u: _unit_id(u) for u in units}
    merged: dict[tuple[str, str], list[str | None]] = {}
    for e in g.edges:
        ua, ub = _unit_of(g, e.src, root), _unit_of(g, e.dst, root)
        if ua == ub or ua not in uid or ub not in uid:
            continue
        merged.setdefault((uid[ua], uid[ub]), []).append(e.label)
    lines: list[str] = []
    for u in units:
        lines.append(f"    {uid[u]}[{_quote(_unit_title(g, u))}]")
    pair_edges: list[tuple[str, str]] = []
    for (a, b), labels in merged.items():
        distinct = {l for l in labels if l}
        if len(distinct) == 1:
            label = next(iter(distinct))
            label = label if label.startswith('"') or re.fullmatch(r"[\w ]+", label) else _quote(label)
            lines.append(f"    {a} -->|{label}| {b}")
        else:                       # several different labels were merged: say nothing rather than something generic
            lines.append(f"    {a} --> {b}")
        pair_edges.append((a, b))
    direction = _pick_direction(list(uid.values()), pair_edges, model_dir)
    return f"flowchart {direction}\n" + "\n".join(lines), len(units)
 
 
def _detail(g: _Graph, sid: str, model_dir: str) -> tuple[str, bool]:
    """The inside of one group, with dashed stand-in boxes for the neighbouring groups it talks to."""
    inside = set(_subtree_nodes(g, sid))
    top = g.sg_parent.get(sid)           # neighbours are named relative to the group's own level
    intra = [e for e in g.edges if e.src in inside and e.dst in inside]
    stub_ids: dict[str, str] = {}
    seen_edges: set[tuple[str, str | None, str, bool]] = set()
    extra_nodes: list[str] = []
    extra_edges: list[str] = []
    for e in g.edges:
        a_in, b_in = e.src in inside, e.dst in inside
        if a_in == b_in:
            continue
        other = e.dst if a_in else e.src
        unit = _unit_of(g, other, top)
        if unit == ("s", sid):
            continue
        sid_stub = f"X_{unit[1]}"
        if unit[1] not in stub_ids:
            stub_ids[unit[1]] = sid_stub
            extra_nodes.append(f"{sid_stub}[{_quote(_unit_title(g, unit))}]:::ext")
        dedupe = (unit[1], e.label, e.src if a_in else e.dst, a_in)
        if dedupe in seen_edges:
            continue
        seen_edges.add(dedupe)
        lab = f"|{e.label}|" if e.label else ""
        if a_in:
            extra_edges.append(f"    {e.src} {e.op}{lab} {sid_stub}")
        else:
            extra_edges.append(f"    {sid_stub} {e.op}{lab} {e.dst}")
    direction = _pick_direction(
        sorted(inside) + list(stub_ids.values()),
        [(e.src, e.dst) for e in intra]
        + [(ln.split()[0], ln.split()[-1]) for ln in extra_edges],
        model_dir)
    # nodes of the group are emitted at top level (the group itself is the diagram), nested groups are kept
    code = _emit(g, sid, inside, intra, extra_nodes, extra_edges, direction)
    return code, bool(extra_nodes)
 
 
# ------------------------------------------------------------------------------------------------------------------
# Splitting strategies
# ------------------------------------------------------------------------------------------------------------------
def _components_table(rows: list[tuple[str, list[str]]]) -> str:
    def clean(t: str) -> str:
        return re.sub(r"\s+", " ", t.replace("`", "'").replace("|", "/")).strip()
    lines = ["**Components.** The analysis records no relationships between these parts, so they are listed instead of drawn.", "",
             "| Group | Components |", "| :--- | :--- |"]
    for title, names in rows:
        lines.append(f"| {clean(title)} | " + ", ".join(f"`{clean(n)}`" for n in names) + " |")
    return "\n".join(lines)
 
 
def _edgeless_table(g: _Graph) -> str:
    groups: dict[str, list[str]] = {}
    for nid in g.order:
        par = g.parent.get(nid)
        groups.setdefault(g.sg_title.get(par, "Components") if par else "Components", []).append(_plain_label(g, nid))
    return _components_table(list(groups.items()))
 
 
def _split_by_groups(g: _Graph, root: str | None, depth: int = 0) -> list[tuple[str | None, str]] | None:
    """Overview of the groups under `root` plus one detail per group. None when this strategy does not apply."""
    groups = [i for k, i in g.children.get(root, []) if k == "s"]
    if len(groups) < 2 and not (groups and len(g.children.get(root, [])) > 1):
        return None
    pieces: list[tuple[str | None, str]] = []
    ov, n_units = _overview(g, root, g.direction)
    if n_units > MAX_NODES + 4:
        return None
    table_rows: list[tuple[str, list[str]]] = []
    if n_units >= 3 and re.search(r"-->|---|==>|-\.->", ov):   # an overview without arrows says nothing
        pieces.append((
            "**Overview.** Each box is a group of related components; the arrows show how the groups work together. "
            "The diagrams that follow open up each group.", ov))
    for sid in groups:
        members = _subtree_nodes(g, sid)
        if len(members) < 2:
            continue
        sub_groups = [i for k, i in g.children.get(sid, []) if k == "s"]
        if len(members) > MAX_NODES and len(sub_groups) >= 2 and depth < 1:
            inner = _split_by_groups(g, sid, depth + 1)
            if inner:
                title = _clean_title(g.sg_title[sid])
                pieces.append((f"**Group: {title}.** This group is itself split into smaller parts.", inner[0][1]))
                pieces += inner[1:]
                continue
        code, has_stubs = _detail(g, sid, g.direction)
        title = _clean_title(g.sg_title[sid])
        member_set = set(members)
        if not has_stubs and not any(e.src in member_set and e.dst in member_set for e in g.edges):
            table_rows.append((title, [_plain_label(g, n) for n in members]))   # no arrows to draw: a list is clearer
            continue
        cap = f"**Detail: {title}.** The components inside this group and how they hand work to each other."
        if has_stubs:
            cap += " Dashed boxes are neighbouring groups it talks to."
        pieces.append((cap, code))
    if table_rows:
        pieces.append((TABLE_CAPTION, _components_table(table_rows)))
    return pieces if len(pieces) > 1 else None
 
 
def _components(g: _Graph) -> list[list[str]]:
    adj: dict[str, set[str]] = {n: set() for n in g.order}
    for e in g.edges:
        adj[e.src].add(e.dst)
        adj[e.dst].add(e.src)
    seen: set[str] = set()
    comps: list[list[str]] = []
    for n in g.order:
        if n in seen:
            continue
        stack, comp = [n], []
        seen.add(n)
        while stack:
            x = stack.pop()
            comp.append(x)
            for y in adj[x]:
                if y not in seen:
                    seen.add(y)
                    stack.append(y)
        comps.append(sorted(comp, key=g.order.index))
    return comps
 
 
def _sub_code(g: _Graph, nodes: list[str], stub_for: dict[str, str] | None = None) -> tuple[str, bool]:
    inside = set(nodes)
    intra = [e for e in g.edges if e.src in inside and e.dst in inside]
    extra_nodes: list[str] = []
    extra_edges: list[str] = []
    made: dict[str, str] = {}
    for e in g.edges:
        a_in, b_in = e.src in inside, e.dst in inside
        if a_in == b_in:
            continue
        other = e.dst if a_in else e.src
        if other not in made:
            made[other] = f"X_{other}"
            extra_nodes.append(f"X_{other}[{_quote(_plain_label(g, other))}]:::ext")
        lab = f"|{e.label}|" if e.label else ""
        extra_edges.append(f"    {e.src} {e.op}{lab} X_{other}" if a_in else f"    X_{other} {e.op}{lab} {e.dst}")
    direction = _pick_direction(nodes + list(made.values()), [(e.src, e.dst) for e in intra], g.direction)
    return _emit(g, None, inside, intra, extra_nodes, extra_edges, direction), bool(extra_nodes)
 
 
def _split_flat(g: _Graph) -> list[tuple[str | None, str]] | None:
    """No groups: split by connected component, or by layer when it is one large component."""
    comps = _components(g)
    bins: list[list[str]] = []
    if len(comps) > 1:
        for comp in comps:
            if bins and len(bins[-1]) + len(comp) <= MAX_NODES:
                bins[-1] += comp
            else:
                bins.append(list(comp))
        if len(bins) < 2:
            return None
        pieces = [(f"**Part {i + 1} of {len(bins)}.** A separate flow, shown on its own so it stays readable.",
                   _sub_code(g, b)[0]) for i, b in enumerate(bins)]
        return pieces
    depth = _layers(g.order, [(e.src, e.dst) for e in g.edges])
    ordered = sorted(g.order, key=lambda n: (depth[n], g.order.index(n)))
    chunks = [ordered[i:i + MAX_NODES] for i in range(0, len(ordered), MAX_NODES)]
    if len(chunks) < 2:
        return None
    pieces = []
    for i, ch in enumerate(chunks):
        code, has = _sub_code(g, ch)
        if code.count(":::ext") > 4:
            return None                    # the cut would cross too many arrows to stay clear: keep one diagram
        cap = f"**Part {i + 1} of {len(chunks)}.** One stage of the flow."
        if has:
            cap += " Dashed boxes are the neighbouring steps it connects to."
        pieces.append((cap, code))
    return pieces
 
 
# ------------------------------------------------------------------------------------------------------------------
# Public API
# ------------------------------------------------------------------------------------------------------------------
def simplify_flowchart(code: str) -> list[tuple[str | None, str]]:
    """Return `[(caption, mermaid_code), ...]`. A single `(None, code)` means "draw it as one diagram".
 
    The code has no `%%{init}%%` line (the caller adds the theme to every piece). Pieces that contain `:::ext`
    need the caller to append the `ext` class definition.
    """
    g = _parse(code)
    if g is None:
        return [(None, code)]
    n_nodes = len(g.order)
    if not g.edges and n_nodes >= 2:
        return [(TABLE_CAPTION, _edgeless_table(g))]      # boxes with no arrows carry no relationship: show a table
    if n_nodes > MAX_NODES:
        pieces = _split_by_groups(g, None) or _split_flat(g)
        if pieces and len(pieces) <= MAX_PIECES:
            return pieces
    # small enough (or no safe split): keep one diagram, only fix a direction that would be too wide
    direction = _pick_direction(g.order, [(e.src, e.dst) for e in g.edges], g.direction)
    if direction != g.direction:
        lines = code.split("\n")
        for k, ln in enumerate(lines):
            if _HEADER_RE.match(ln):
                lines[k] = f"flowchart {direction}"
                break
        return [(None, "\n".join(lines))]
    return [(None, code)]
 
 
