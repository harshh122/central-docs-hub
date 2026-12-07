"""Deterministic facts extracted from the analysis JSON (no LLM involved).

The five overview pages used to be written from a small keyword-matched slice of the analysis, so facts such as the
60 platform objects, the DTOs, the OSGi configuration classes, the JAX-RS applications, the lifecycle classes and the
Dockerfiles never reached the model. This module extracts those facts in Python and renders them as tables, so they
appear on the pages whether or not the model summarises them well.

Layers:
* generic rules (annotation, class, Gradle, file-type and import data) work for any project that the analyzer covers;
* platform rules (which annotation marks a DTO, how REST base paths are declared, auth/infra keywords ...) come from
  the profile (see profile.py). Without a profile the profile-based facts are simply empty.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from typing import Any, Iterable

from .preprocessor import _extract_repo_module

DICTIONARY_SLUG = "data-dictionary"
MAX_FIELDS_SHOWN = 14


# ------------------------------------------------------------------------------------------------------------------
# small helpers
# ------------------------------------------------------------------------------------------------------------------
def _cell(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text)).replace("|", "\\|").replace("\n", " ").strip()


def _code(text: Any) -> str:
    t = re.sub(r"\s+", " ", str(text)).replace("`", "'").strip()
    return f"`{_cell(t)}`" if t else "—"


def _anns(c: dict[str, Any]) -> list[str]:
    return [str(a) for a in (c.get("annotations") or [])]


def _path(c: dict[str, Any]) -> str:
    return str((c.get("fileMetadata") or {}).get("relativePath", ""))


def _rel(c: dict[str, Any], key: str) -> Any:
    return (c.get("relationships") or {}).get(key)


def _walk_strings(obj: Any) -> Iterable[str]:
    stack = [obj]
    while stack:
        x = stack.pop()
        if isinstance(x, str):
            yield x
        elif isinstance(x, dict):
            stack.extend(x.values())
        elif isinstance(x, list):
            stack.extend(x)


def _leaf_name(path: str) -> str:
    return path.strip("/").rsplit("/", 1)[-1]


# ------------------------------------------------------------------------------------------------------------------
# extraction
# ------------------------------------------------------------------------------------------------------------------
class _ModuleIndex:
    """Maps a file path to the Gradle module that contains it (longest module path wins)."""

    def __init__(self, modules: list[dict[str, Any]]):
        self.items = sorted(
            ((str(m.get("moduleName") or ""), str(m.get("modulePath") or "").strip("/")) for m in modules if isinstance(m, dict)),
            key=lambda t: -len(t[1]),
        )

    def leaf(self, file_path: str) -> tuple[str, str]:
        p = file_path.strip("/")
        for name, mp in self.items:
            if mp and (p == mp or p.startswith(mp + "/")):
                return name, mp
        grp = _extract_repo_module(file_path)
        return _leaf_name(grp), grp


def _lifecycle_kind(c: dict[str, Any], rules: list[dict[str, Any]]) -> tuple[str, str] | None:
    name = str(c.get("className") or "")
    ifaces = [str(i) for i in (_rel(c, "implementedInterfaces") or [])]
    ext = str(_rel(c, "extendedClass") or "")
    services: list[str] = []
    for a in c.get("annotationAttributes") or []:
        if a.get("annotationName") == "Component":
            s = (a.get("attributes") or {}).get("service")
            if s:
                services += [str(x).strip('"') for x in (s if isinstance(s, list) else [s])]
    for rule in rules:
        for e in rule.get("extends") or []:
            if ext == e:
                return rule["kind"], f"extends {e}"
        for i in rule.get("implements") or []:
            if i in ifaces:
                return rule["kind"], f"implements {i}"
        for s in rule.get("service") or []:
            if any(s == x or x.endswith(s) for x in services):
                return rule["kind"], f"registered as {s.replace('.class', '')}"
        if name.endswith(tuple(rule.get("suffix") or ())):
            return rule["kind"], "class name"
    return None


def build_facts(
    modules_raw: dict[str, Any] | None,
    ce_raw: dict[str, Any] | None,
    profile: dict[str, Any] | None = None,
    repo_raw: dict[str, Any] | None = None,
    frag_raw: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Extract every fact once. Missing inputs or missing profile rules give empty sections, never guesses."""
    profile = profile or {}
    modules_raw = modules_raw or {}
    ce_raw = ce_raw or {}
    mods = [m for m in (modules_raw.get("modules") or []) if isinstance(m, dict)]
    index = _ModuleIndex(mods)
    classes = [c for c in ((modules_raw.get("javaAnalysis") or {}).get("classes") or []) if isinstance(c, dict)]

    facts: dict[str, Any] = {"profile": profile.get("name", ""), "profileLoaded": bool(profile)}

    # --- every module (the directory pages group modules; this keeps all of them visible) ---------------------------
    class_count: dict[str, int] = defaultdict(int)
    for c in classes:
        class_count[index.leaf(_path(c))[0]] += 1
    facts["modules"] = [
        {"name": str(m.get("moduleName") or ""), "path": str(m.get("modulePath") or "").strip("/"),
         "group": _extract_repo_module(str(m.get("modulePath") or "") + "/x"), "classes": class_count.get(str(m.get("moduleName") or ""), 0)}
        for m in mods
    ]

    # --- platform objects used by the frontend (profile: object_endpoint_regex) ---------------------------------------
    objects: dict[str, set[str]] = defaultdict(set)
    pat_src = profile.get("object_endpoint_regex")
    if pat_src:
        pat = re.compile(pat_src)
        for ce in ce_raw.get("clientExtensions") or []:
            if not isinstance(ce, dict):
                continue
            for s in _walk_strings(ce):
                if "/o/" in s:
                    for m in pat.finditer(s):
                        objects[m.group(1)].add(str(ce.get("extensionName") or ""))
    facts["objects"] = [{"name": k, "usedBy": sorted(v)} for k, v in sorted(objects.items())]

    # --- batch extensions: where object definitions are seeded --------------------------------------------------------
    batches = []
    for ce in ce_raw.get("clientExtensions") or []:
        if isinstance(ce, dict) and any(str(((cf or {}).get("type") or "")).lower() == "batch" for cf in (ce.get("configurations") or [])):
            folders = [str(a.get("from")) for a in (ce.get("assemble") or []) if isinstance(a, dict) and a.get("from")]
            entities: list[str] = []
            for df in ce.get("dataFiles") or []:
                for e in (df or {}).get("entities") or []:
                    nm = str((e or {}).get("name") or "")
                    if nm and nm not in entities:
                        entities.append(nm)
            batches.append({"name": str(ce.get("extensionName")), "path": str(ce.get("extensionPath") or "").strip("/"),
                            "folders": folders[:20], "entities": entities[:20]})
    facts["batchExtensions"] = batches

    # --- DTOs (profile: dto.annotation) -------------------------------------------------------------------------------
    dto_cfg = profile.get("dto") or {}
    dtos: list[dict[str, Any]] = []
    if dto_cfg.get("annotation"):
        wrap = tuple(dto_cfg.get("wrapper_suffixes") or ())
        keep = set(dto_cfg.get("field_annotations") or [])
        for c in classes:
            if dto_cfg["annotation"] not in _anns(c):
                continue
            fields = []
            for f in c.get("fields") or []:
                fname = str(f.get("fieldName") or "")
                if not fname or fname.startswith("_"):
                    continue
                if keep and not (keep & {str(a) for a in (f.get("annotations") or [])}):
                    continue
                fields.append(f"{fname}:{f.get('fieldType') or '?'}")
            name = str(c.get("className") or "")
            dtos.append({"module": index.leaf(_path(c))[0], "dto": name, "fields": fields,
                         "kind": "request/response wrapper" if name.endswith(wrap) and wrap else "domain entity"})
    dtos.sort(key=lambda d: (d["module"], d["dto"]))
    facts["dtos"] = dtos

    # --- OSGi configuration classes (profile: config_class.annotation) ------------------------------------------------
    cfg_ann = (profile.get("config_class") or {}).get("annotation")
    cfgs = []
    if cfg_ann:
        for c in classes:
            if cfg_ann in _anns(c):
                ocd_id = ""
                for a in c.get("annotationAttributes") or []:
                    if a.get("annotationName") == cfg_ann:
                        ocd_id = str((a.get("attributes") or {}).get("id") or "").strip('"')
                cfgs.append({"module": index.leaf(_path(c))[0], "class": str(c.get("className")), "id": ocd_id,
                             "package": str(c.get("packageName") or "")})
    cfgs.sort(key=lambda d: (d["module"], d["class"]))
    facts["configClasses"] = cfgs

    # --- JAX-RS applications + their base URIs (profile: rest_app) ----------------------------------------------------
    ra = profile.get("rest_app") or {}
    base_by_class: dict[str, str] = {}
    base_to_module: dict[str, str] = {}
    for r in (modules_raw.get("liferayAssets") or {}).get("restApis") or []:
        st = (r or {}).get("settings") or {}
        base = str(st.get(ra.get("base_uri_setting", "application.baseURI")) or "")
        if not base:
            continue
        base_to_module.setdefault(base, index.leaf(str(r.get("filePath") or ""))[0])
        cls = str(st.get(ra.get("class_setting", "application.className")) or "")
        if cls:
            base_by_class.setdefault(cls, base)
    apps = []
    if ra.get("extends"):
        for c in classes:
            if str(_rel(c, "extendedClass") or "") == ra["extends"]:
                cname = str(c.get("className"))
                apps.append({"module": index.leaf(_path(c))[0], "app": cname, "baseURI": base_by_class.get(cname, "")})
    apps.sort(key=lambda d: (d["module"], d["app"]))
    facts["restApps"] = apps
    facts["baseUris"] = [{"baseURI": b, "module": m} for b, m in sorted(base_to_module.items())]

    # --- lifecycle / entry-point classes (profile: lifecycle_rules) ---------------------------------------------------
    rules = profile.get("lifecycle_rules") or []
    life = []
    if rules:
        for c in classes:
            hit = _lifecycle_kind(c, rules)
            if hit:
                life.append({"module": index.leaf(_path(c))[0], "class": str(c.get("className")), "kind": hit[0], "evidence": hit[1]})
    life.sort(key=lambda d: (d["kind"], d["module"], d["class"]))
    facts["lifecycle"] = life

    # --- Dockerfiles (generic: fileType) ------------------------------------------------------------------------------
    types = set((profile.get("infrastructure") or {}).get("config_file_types") or ["DOCKER"])
    docker = []
    for src in (ce_raw, modules_raw):
        for f in src.get("configurationFiles") or []:
            if isinstance(f, dict) and f.get("fileType") in types:
                docker.append(str(f.get("filePath") or f.get("relativePath") or ""))
    facts["dockerfiles"] = sorted({d for d in docker if d})

    # --- authentication / infrastructure modules and classes (profile keywords) ---------------------------------------
    def _by_keywords(cfg: dict[str, Any], exclude_markers: tuple[str, ...] = ()) -> dict[str, Any]:
        mk = [k.lower() for k in cfg.get("module_keywords") or []]
        ck = [k for k in cfg.get("class_keywords") or []]
        picked = [m for m in facts["modules"] if mk and any(k in (m["name"] + "/" + m["path"]).lower() for k in mk)
                  and not any(x in m["path"] for x in exclude_markers)]
        names = {m["name"] for m in picked}
        cls = []
        for c in classes:
            leaf = index.leaf(_path(c))[0]
            cn = str(c.get("className") or "")
            if leaf in names and (any(k in cn for k in ck) or _lifecycle_kind(c, rules)):
                cls.append({"module": leaf, "class": cn, "package": str(c.get("packageName") or "")})
        cls.sort(key=lambda d: (d["module"], d["class"]))
        return {"modules": picked, "classes": cls}

    facts["authentication"] = _by_keywords(profile.get("authentication") or {})
    infra_cfg = profile.get("infrastructure") or {}
    facts["infrastructure"] = _by_keywords(infra_cfg, tuple(infra_cfg.get("exclude_path_markers") or ()))
    facts["infraExcludePatterns"] = [p.lower() for p in infra_cfg.get("exclude_config_patterns") or []]
    facts["infraExcludeMarkers"] = [p.lower() for p in infra_cfg.get("exclude_path_markers") or []]

    # --- evidence for relations (used to drop arrows the data does not support) --------------------------------------
    facts["evidence"] = _build_edge_evidence(facts, modules_raw, ce_raw, repo_raw, frag_raw, profile)
    return facts


# ------------------------------------------------------------------------------------------------------------------
# relation evidence
# ------------------------------------------------------------------------------------------------------------------
def _pair(a: str, b: str) -> str:
    return "||".join(sorted((a, b)))


def _imports(files: Iterable[dict[str, Any]]) -> Iterable[tuple[str, str]]:
    for f in files:
        if not isinstance(f, dict):
            continue
        for i in (f.get("importExportAnalysis") or {}).get("imports") or []:
            yield str(f.get("filePath") or ""), str((i or {}).get("source") or "")


def _build_edge_evidence(facts: dict[str, Any], modules_raw: dict[str, Any], ce_raw: dict[str, Any],
                         repo_raw: dict[str, Any] | None, frag_raw: dict[str, Any] | None,
                         profile: dict[str, Any]) -> dict[str, Any]:
    """Entities (modules, shared packages, client extensions) and the undirected pairs that the data connects."""
    entities: dict[str, str] = {}          # lower-case label -> entity key
    edges: set[str] = set()
    group_of: dict[str, str] = {}

    for m in facts["modules"]:
        entities[m["name"].lower()] = f"module:{m['name']}"
        g = _leaf_name(m["group"])
        entities.setdefault(g.lower(), f"module:{g}")
        group_of[m["name"]] = g
    ce_names = [str(c.get("extensionName") or "") for c in (ce_raw.get("clientExtensions") or []) if isinstance(c, dict)]
    for n in ce_names:
        if n:
            entities[n.lower()] = f"ce:{n}"

    # module -> module: Gradle PROJECT dependencies (leaf and group level)
    path_to_name = {m["path"]: m["name"] for m in facts["modules"]}
    name_to_path = {m["name"]: m["path"] for m in facts["modules"]}
    group_deps: set[tuple[str, str]] = set()          # directed, between documented (folder-level) modules
    for entry in ((modules_raw.get("gradleAnalysis") or {}).get("moduleGradleFiles") or []):
        src = str(entry.get("moduleName") or "")
        for d in entry.get("dependencies") or []:
            if d.get("dependencyType") != "PROJECT" or not d.get("projectPath"):
                continue
            dst = str(d["projectPath"]).strip(":").replace(":", "/")
            dst_name = path_to_name.get(dst) or _leaf_name(dst)
            if src and dst_name and src != dst_name:
                edges.add(_pair(f"module:{src}", f"module:{dst_name}"))
                gs, gd = group_of.get(src), group_of.get(dst_name)
                if gs and gd and gs != gd:
                    edges.add(_pair(f"module:{gs}", f"module:{gd}"))
                sp, dp = name_to_path.get(src), path_to_name and (dst if dst in path_to_name else name_to_path.get(dst_name))
                if sp and dp:
                    gsp, gdp = _extract_repo_module(sp + "/x"), _extract_repo_module(dp + "/x")
                    if gsp != gdp:
                        group_deps.add((gsp, gdp))

    # client extension -> module: the /o/<baseURI>/ prefix appears in the extension's URLs
    base_to_module = {b["baseURI"]: b["module"] for b in facts["baseUris"]}
    ce_serving: dict[str, dict[str, str]] = {}
    for ce in ce_raw.get("clientExtensions") or []:
        if not isinstance(ce, dict):
            continue
        name = str(ce.get("extensionName") or "")
        text = "\n".join(s for s in _walk_strings(ce) if "/o/" in s)
        for base, mod in base_to_module.items():
            if f"/o{base}" in text and name:
                edges.add(_pair(f"ce:{name}", f"module:{mod}"))
                g = group_of.get(mod)
                if g:
                    edges.add(_pair(f"ce:{name}", f"module:{g}"))
                ce_serving.setdefault(name, {})[base] = mod
    facts["ceServedBy"] = ce_serving

    # shared packages: imports like "@package/ui" from client extensions, fragments, modules and other packages
    prefix = profile.get("frontend_package_import_prefix") or ""
    root = profile.get("shared_package_root") or "packages"
    pkgs: set[str] = set()

    def _pkg(src: str) -> str | None:
        if prefix and src.startswith(prefix):
            return f"{root}/{src[len(prefix):].split('/')[0]}"
        return None

    def _owner(path: str) -> str | None:
        p = path.replace("\\", "/").strip("/")
        if p.startswith(root + "/"):
            return f"pkg:{root}/{p.split('/')[1]}"
        return None

    for ce in ce_raw.get("clientExtensions") or []:
        if not isinstance(ce, dict):
            continue
        name = str(ce.get("extensionName") or "")
        for _fp, src in _imports(ce.get("frontendFiles") or []):
            p = _pkg(src)
            if p and name:
                pkgs.add(p)
                edges.add(_pair(f"ce:{name}", f"pkg:{p}"))
    for fp, src in _imports((repo_raw or {}).get("frontendAnalysis") or []):
        p, own = _pkg(src), _owner(fp)
        if p:
            pkgs.add(p)
        if p and own and own != f"pkg:{p}":
            edges.add(_pair(own, f"pkg:{p}"))
    mod_index = _ModuleIndex(modules_raw.get("modules") or [])
    for fp, src in _imports((modules_raw or {}).get("frontendAnalysis") or []):
        p = _pkg(src)
        if p:
            pkgs.add(p)
            mod = mod_index.leaf(fp)[0] if mod_index.items else ""
            if mod:
                edges.add(_pair(f"module:{mod}", f"pkg:{p}"))
    frag_pkg_edges: set[str] = set()
    for fp, src in _imports((frag_raw or {}).get("frontendAnalysis") or []):
        p = _pkg(src)
        if p:
            pkgs.add(p)
            frag_pkg_edges.add(f"fragment||pkg:{p}")
    for f in (repo_raw or {}).get("frontendAnalysis") or []:
        own = _owner(str((f or {}).get("filePath") or ""))
        if own:
            pkgs.add(own[4:])
    for p in pkgs:
        entities[p.lower()] = f"pkg:{p}"
    # "any module / any fragment / any client extension uses this package" (for generic boxes such as "Fragments")
    category_edges = set(frag_pkg_edges)
    for e in edges:
        a, b = e.split("||")
        for x, y in ((a, b), (b, a)):
            if y.startswith("pkg:") and x.startswith(("ce:", "module:")):
                category_edges.add(f"{x.split(':', 1)[0]}||{y}")
    return {"entities": entities, "edges": sorted(edges), "packages": sorted(pkgs), "categoryEdges": sorted(category_edges),
            "gradleGroupDeps": sorted([list(t) for t in group_deps])}


def add_module_dependencies(facts: dict[str, Any], mod_items: list[dict[str, Any]]) -> None:
    """Add the module-to-module edges the Java analysis found (a module uses packages another one defines)."""
    ev = facts.setdefault("evidence", {"entities": {}, "edges": [], "packages": []})
    edges = set(ev["edges"])
    for it in mod_items:
        src = _leaf_name(str(it.get("module") or ""))
        for dep in it.get("dependsOn") or []:
            dst = _leaf_name(str(dep))
            if src and dst and src != dst:
                edges.add(_pair(f"module:{src}", f"module:{dst}"))
    ev["edges"] = sorted(edges)
    # Gradle PROJECT dependencies, merged into the per-module "depends on" / "used by" lists the pages are built from
    by_mod = {str(it.get("module") or "").strip("/"): it for it in mod_items}
    for src, dst in ev.get("gradleGroupDeps") or []:
        if src == dst or src not in by_mod or dst not in by_mod:
            continue
        a, b = by_mod[src], by_mod[dst]
        a["dependsOn"] = sorted({*(a.get("dependsOn") or []), dst})[:15]
        b["usedBy"] = sorted({*(b.get("usedBy") or []), src})[:15]


def resolve_entity(facts: dict[str, Any], label: str) -> str | None:
    t = re.sub(r"[`\"'*]", "", re.sub(r"<br\s*/?>", " ", label or "")).strip().lower()
    ents = (facts.get("evidence") or {}).get("entities", {})
    if t in ents:
        return ents[t]
    m = re.search(r"packages/[\w.\-]+", t)          # e.g. "Shared SDK Package (packages/sdk)"
    return ents.get(m.group(0)) if m else None


_CATEGORY_WORDS = (("module", r"\bmodules?\b"), ("ce", r"\bclient[- ]extensions?\b"), ("fragment", r"\bfragments?\b"))


def resolve_categories(label: str) -> set[str]:
    """Generic boxes such as "Backend Modules" or "Client Extensions & Fragments" -> {module, ce, fragment} subset."""
    t = (label or "").lower()
    return {k for k, rx in _CATEGORY_WORDS if re.search(rx, t)}


def category_has_evidence(facts: dict[str, Any], kinds: set[str], pkg_key: str) -> bool:
    ce = set((facts.get("evidence") or {}).get("categoryEdges") or [])
    return any(f"{k}||{pkg_key}" in ce for k in kinds)


def has_evidence(facts: dict[str, Any], a_key: str, b_key: str) -> bool:
    return _pair(a_key, b_key) in set((facts.get("evidence") or {}).get("edges") or [])


# ------------------------------------------------------------------------------------------------------------------
# rendering (MDX tables)
# ------------------------------------------------------------------------------------------------------------------
def _table(header: list[str], rows: list[list[str]], align_right: set[int] | None = None) -> str:
    if not rows:
        return ""
    sep = ["---:" if i in (align_right or set()) else ":---" for i in range(len(header))]
    out = ["| " + " | ".join(header) + " |", "| " + " | ".join(sep) + " |"]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(out) + "\n"


def _main_entities(facts: dict[str, Any], per_module: int = 8) -> dict[str, list[str]]:
    out: dict[str, list[str]] = defaultdict(list)
    for d in facts.get("dtos") or []:
        if d["kind"] == "domain entity" and len(out[d["module"]]) < per_module:
            out[d["module"]].append(d["dto"])
    return out


def compact_facts_for_model(cat: str, facts: dict[str, Any]) -> dict[str, Any]:
    """Small, verified payload the model may rely on for one overview page (the tables themselves are added later)."""
    f = facts or {}
    if cat == "database":
        return {
            "platformObjects": [o["name"] for o in f.get("objects") or []],
            "platformObjectCount": len(f.get("objects") or []),
            "domainEntitiesByModule": _main_entities(f, 6),
            "dtoTotal": len(f.get("dtos") or []),
            "batchExtensions": f.get("batchExtensions") or [],
            "note": "Full lists are appended to the page as generated tables; describe the data model, do not re-list them.",
        }
    if cat == "authentication":
        a = f.get("authentication") or {}
        return {
            "modules": [{"name": m["name"], "path": m["path"]} for m in a.get("modules") or []][:40],
            "components": [{"class": c["class"], "module": c["module"]} for c in a.get("classes") or []][:60],
            "note": "Components are independent: no call order is known. Describe each by what triggers it, never as a chain.",
        }
    if cat == "integrations":
        return {"restApplications": [{"app": a["app"], "module": a["module"], "baseURI": a["baseURI"]} for a in f.get("restApps") or []],
                "note": "The full API inventory is appended to the page as a generated table."}
    if cat == "infrastructure":
        i = f.get("infrastructure") or {}
        return {
            "modules": [{"name": m["name"], "path": m["path"]} for m in i.get("modules") or []],
            "configurationClasses": [c["class"] for c in i.get("classes") or []][:40],
            "dockerfiles": f.get("dockerfiles") or [],
            "note": "Describe what these modules and files show; npm tooling (eslint, vite, dotenv) is build tooling, not runtime infrastructure.",
        }
    if cat == "architecture":
        ev = f.get("evidence") or {}
        return {"verifiedRelations": [p.replace("||", "  <->  ") for p in ev.get("edges") or []][:400],
                "sharedPackages": ev.get("packages") or [],
                "note": "Draw an arrow between two modules, packages or client extensions only if the pair is listed here."}
    return {}


def render_reference(cat: str, facts: dict[str, Any]) -> str:
    """Generated tables appended to an overview page (empty when the facts are not available)."""
    f = facts or {}
    out: list[str] = []
    if cat == "database":
        objs = f.get("objects") or []
        if objs:
            rows = [[_code(o["name"]), str(len(o["usedBy"])), ", ".join(_code(x) for x in o["usedBy"][:4]) + (" …" if len(o["usedBy"]) > 4 else "")] for o in objs]
            out += ["## Platform Objects Used by the Frontend", "",
                    f"The client extensions read and write {len(objs)} distinct platform objects through `/o/c/<object>` endpoints.", "",
                    _table(["Object", "Client extensions", "Used by"], rows, {1})]
        if f.get("batchExtensions"):
            rows = [[_code(b["name"]), ", ".join(_code(x) for x in b["folders"]) or "—", ", ".join(_code(x) for x in b.get("entities", [])[:6]) or "—"]
                    for b in f["batchExtensions"]]
            out += ["## Where Object Definitions Are Seeded", "", "Batch client extensions carry the object definitions and seed data.", "",
                    _table(["Batch extension", "Batch folders", "Entities in the data files"], rows)]
        ents = _main_entities(f)
        if ents:
            counts: dict[str, int] = defaultdict(int)
            for d in f.get("dtos") or []:
                counts[d["module"]] += 1
            rows = [[_code(m), str(counts[m]), ", ".join(_code(x) for x in names)] for m, names in sorted(ents.items())]
            out += ["## Domain Entities by Module", "",
                    f"The REST API modules define {len(f.get('dtos') or [])} DTO classes. The main domain entities of each module are listed here; "
                    f"every DTO with its fields is in the [Data Dictionary](./{DICTIONARY_SLUG}.mdx).", "",
                    _table(["Module", "DTOs", "Main domain entities"], rows, {1})]
    elif cat == "authentication":
        a = f.get("authentication") or {}
        kinds = {(x["module"], x["class"]): x for x in f.get("lifecycle") or []}
        rows = []
        for c in a.get("classes") or []:
            k = kinds.get((c["module"], c["class"]))
            rows.append([_code(c["class"]), _code(c["module"]), (k["kind"] + " (" + k["evidence"] + ")") if k else "component"])
        if rows:
            out += ["## Authentication Components", "",
                    "These classes come from the login, Keycloak, OIDC and provisioning modules. The analysis has no call graph, so they are "
                    "listed as independent components with the trigger type the code declares, not as an ordered sequence.", "",
                    _table(["Class", "Module", "Kind (evidence)"], rows)]
        cfg = [c for c in f.get("configClasses") or [] if c["module"] in {m["name"] for m in a.get("modules") or []}]
        if cfg:
            out += ["## Authentication Configuration Classes", "", _table(["Configuration class", "Module"], [[_code(c["class"]), _code(c["module"])] for c in cfg])]
    elif cat == "integrations":
        apps = f.get("restApps") or []
        if apps:
            rows = [[_code(a["module"]), _code(a["app"]), _code(a["baseURI"]) if a["baseURI"] else "no base URI in the analysis"] for a in apps]
            out += ["## REST API Inventory", "", f"{len(apps)} JAX-RS applications were found, one per row, with the base path each is served under.", "",
                    _table(["Module", "Application", "Base URI"], rows)]
    elif cat == "infrastructure":
        i = f.get("infrastructure") or {}
        if i.get("modules"):
            rows = [[_code(m["name"]), _code(m["path"]), str(m["classes"])] for m in i["modules"]]
            out += ["## Deployment and Platform Modules", "",
                    "Modules that provision or talk to the deployment platform (Kubernetes, AWS), plus logging and mail.", "",
                    _table(["Module", "Path", "Classes"], rows, {2})]
        if i.get("classes"):
            out += ["## Infrastructure Classes", "", _table(["Class", "Module"], [[_code(c["class"]), _code(c["module"])] for c in i["classes"]])]
        if f.get("dockerfiles"):
            out += ["## Container Images", "", "Dockerfiles found in the analysis:", "",
                    _table(["Dockerfile"], [[_code(d)] for d in f["dockerfiles"]])]
    elif cat == "architecture":
        life = f.get("lifecycle") or []
        if life:
            by_kind: dict[str, int] = defaultdict(int)
            for x in life:
                by_kind[x["kind"]] += 1
            out += ["## Runtime Entry Points", "",
                    f"The code declares {len(life)} entry-point classes. They are independent: the analysis shows what triggers each one, not the order they run in.", "",
                    _table(["Kind", "Classes"], [[k, str(v)] for k, v in sorted(by_kind.items())], {1}),
                    _table(["Class", "Kind", "Module", "Evidence"], [[_code(x["class"]), x["kind"], _code(x["module"]), x["evidence"]] for x in life])]
    return "\n".join(s for s in out if s).rstrip() + "\n" if out else ""


def render_modules_reference(facts: dict[str, Any]) -> str:
    """Appended to the modules directory: every Gradle module, all configuration classes, REST apps and entry points."""
    f = facts or {}
    out: list[str] = []
    mods = f.get("modules") or []
    if mods:
        out += ["## All Gradle Modules", "",
                f"The directory above groups modules by folder. This table names every one of the {len(mods)} modules in the analysis.", "",
                _table(["Module", "Path", "Group", "Classes"], [[_code(m["name"]), _code(m["path"]), _code(_leaf_name(m["group"])), str(m["classes"])] for m in mods], {3})]
    cfg = f.get("configClasses") or []
    if cfg:
        out += ["## OSGi Configuration Classes", "", f"{len(cfg)} configuration classes.", "",
                _table(["Configuration class", "Module", "Configuration id"], [[_code(c["class"]), _code(c["module"]), _code(c["id"])] for c in cfg])]
    apps = f.get("restApps") or []
    if apps:
        out += ["## JAX-RS Applications by Module", "",
                _table(["Module", "Application", "Base URI"], [[_code(a["module"]), _code(a["app"]), _code(a["baseURI"]) if a["baseURI"] else "—"] for a in apps])]
    life = f.get("lifecycle") or []
    if life:
        out += ["## Entry-Point Classes", "", "Schedulers, lifecycle actions, filters, portlets, MVC commands and model listeners.", "",
                _table(["Class", "Kind", "Module", "Evidence"], [[_code(x["class"]), x["kind"], _code(x["module"]), x["evidence"]] for x in life])]
    return "\n".join(out).rstrip() + "\n" if out else ""


def render_dictionary_page(facts: dict[str, Any], position: float = 3.5) -> str:
    """The generated DTO reference (no LLM): module, DTO, fields (name:type), kind."""
    dtos = (facts or {}).get("dtos") or []
    if not dtos:
        return ""
    lines = ["---", 'title: "Data Dictionary"', 'sidebar_label: "Data Dictionary"', f"sidebar_position: {position}",
             'description: "Every DTO class of the REST API modules with its fields, generated from the analysis."', "---", "",
             f"This page lists all {len(dtos)} DTO classes of the REST API modules. It is generated directly from the analysis JSON, "
             "so it is complete and not summarised. A DTO is marked as a domain entity unless its name ends like a request or response wrapper.", "",
             "Back to the [Data Architecture](./data-architecture.mdx) overview.", ""]
    by_mod: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for d in dtos:
        by_mod[d["module"]].append(d)
    for mod, items in sorted(by_mod.items()):
        lines += [f"## {mod}", ""]
        rows = []
        for d in items:
            shown = d["fields"][:MAX_FIELDS_SHOWN]
            more = f" (+{len(d['fields']) - MAX_FIELDS_SHOWN} more)" if len(d["fields"]) > MAX_FIELDS_SHOWN else ""
            rows.append([_code(d["dto"]), ", ".join(_code(x) for x in shown) + more if shown else "—", d["kind"]])
        lines += [_table(["DTO", "Fields (name:type)", "Kind"], rows)]
    return "\n".join(lines).rstrip() + "\n"
