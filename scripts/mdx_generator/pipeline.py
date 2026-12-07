from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any
from urllib.parse import quote

from .chunker import split_payload
from .compiler import GeminiMdxCompiler
from .config import (
    ALLOWED_PORTALS,
    CATEGORY_ORDER,
    CHUNK_TOKEN_BUDGET,
    DEFAULT_API_PORTAL,
    DEFAULT_FRONTEND_PORTAL,
    FatalLLMError,
    GENERIC_IMAGE_STEMS,
    IGNORED_DIR_NAMES,
    IMAGE_EXTENSIONS,
    MAX_ENDPOINTS_PER_MDX,
    MAX_LIFERAY_API_FILES,
    OCR_CONCURRENCY,
    PORTAL_DISPLAY_NAMES,
    PORTAL_SIDEBAR_POSITIONS,
    PROMPT_VERSION,
    REDACT_PERSON_NAMES,
    REDACT_SCREENSHOTS,
    REDACT_TERMS,
    TECHNICAL_CATEGORIES,
    TECH_EXTRA_KEYWORDS,
    TECH_WRITE_README,
    logger,
)
from .preprocessor import (
    compact_repository_analysis_v2,
    compact_technical_json,
    extract_client_extensions_v2,
    extract_fragments_v2,
    extract_modules_analysis_v2,
    extract_structured_frontend_fields,
    load_and_check_json_file,
    slugify,
)
from .facts import (
    DICTIONARY_SLUG,
    add_module_dependencies,
    build_facts,
    compact_facts_for_model,
    render_dictionary_page,
    render_modules_reference,
    render_reference,
)
from .profile import load_profile
from .tech_enrich import (
    annotate_connections,
    build_static_fragment_body,
    finalize_technical_mdx,
    move_scope_section_last,
    render_connections_section,
    static_fragment_description,
    theme_mermaid_blocks,
    themed_flowchart,
)
from .redactor import collect_pii_terms, redact_image
from .prompts import TECHNICAL_SYSTEM_PROMPT
from .schemas import BackendApiBundle, FrontendPageItem, TechnicalDocItem
from .site_graph import (
    build_site_graph,
    build_site_graph_from_navigation,
    build_welcome_mdx,
    compute_relative_doc_link,
    load_or_build_portal_structure,
    normalize_route_path,
)

# Output folder mapping under docusaurus/docs/
PORTAL_OUTPUT_DIRS: dict[str, tuple[str, str, str]] = {
    # portal_key -> (root_dir_name, user_guide_subdir, user_guide_label)
    "client": ("client-documentation", "user-guide", "User Guide"),
    "asponte": ("client-documentation", "user-guide", "User Guide"),
    "public": ("govcon360-system-documentation", "user-guide", "User Guide"),
    "govcon360": ("govcon360-system-documentation", "user-guide", "User Guide"),
    "admin": ("admin-documentation", "admin-user-guide", "Admin User Guide"),
}

HTTP_METHOD_ORDER = ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD")

TECHNICAL_CATEGORY_META: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "architecture": (
        "Architecture",
        "System purpose, building blocks, runtime view, and how requests and data flow between them.",
        (),
    ),
    "database": (
        "Data Architecture",
        "Data stores, data model, ownership, and how data is read, written, and moved.",
        ("datalake", "object", "batch", "upgrade", "data", "export", "schema", "database", "db", "entity", "persistence"),
    ),
    "authentication": (
        "Authentication",
        "Sign-in, token and session validation, and authorization flows.",
        ("login", "sso", "auth", "oauth", "jwt", "token", "session", "identity", "user-management", "captcha", "security"),
    ),
    "integrations": (
        "Integrations",
        "External systems the platform talks to, how, and why.",
        ("integration", "webhook", "enrichment", "commerce", "billing", "notification", "email", "partner", "external"),
    ),
    "infrastructure": (
        "Infrastructure",
        "What runs in the deployment platform, how services connect, how configuration is delivered, and where logs live.",
        ("config", "docker", "deploy", "log", "analytics", "provisioning", "override", "env"),
    ),
}


def atomic_write_text(target_path: Path, content: str) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="\n", dir=str(target_path.parent),
        delete=False, prefix=".tmp_", suffix=".tmp",
    ) as tmp:
        tmp.write(content)
        tmp_path = Path(tmp.name)
    # Retry os.replace on Windows where antivirus / VS Code file watchers briefly lock target_path
    for attempt in range(6):
        try:
            os.replace(tmp_path, target_path)
            return
        except PermissionError:
            if attempt < 5:
                time.sleep(0.05 * (attempt + 1))
            else:
                try:
                    target_path.write_text(content, encoding="utf-8", newline="\n")
                finally:
                    tmp_path.unlink(missing_ok=True)
                return


def write_docusaurus_category_json(
    folder_path: Path,
    label: str,
    position: int,
    description: str,
    *,
    use_index_doc: bool = False,
) -> None:
    """Write _category_.json. When `use_index_doc=True`, omit generated-index so Docusaurus binds index.mdx."""
    payload: dict[str, Any] = {"label": label, "position": position}
    if not use_index_doc:
        payload["link"] = {"type": "generated-index", "title": label, "description": description}
    atomic_write_text(folder_path / "_category_.json", json.dumps(payload, indent=2) + "\n")


def compute_sha256(data: Any) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _natural_sort_key(path: Path) -> list[Any]:
    parts = re.split(r"(\d+)", str(path).lower())
    return [int(p) if p.isdigit() else p for p in parts]


def _is_ignored_json(path: Path) -> bool:
    name = path.name.lower()
    if name.startswith(".") or name in ("_category_.json", "crawl-summary.json") or name.endswith(("manifest.json", "-flow.json")):
        return True
    return any(part.lower() in IGNORED_DIR_NAMES or part.lower() == "navigation" for part in path.parts[:-1])


def find_json_files(input_dir: Path) -> list[Path]:
    if not input_dir.is_dir():
        raise FileNotFoundError(f"Directory not found: {input_dir}")
    files = sorted(
        (p for p in input_dir.rglob("*.json") if p.is_file() and not _is_ignored_json(p)),
        key=_natural_sort_key,
    )
    if not files:
        raise FileNotFoundError(f"No *.json files found in {input_dir}")
    return files


def _safe_endpoint_slug(method: str, path: str, seen: set[str], max_len: int = 56) -> str:
    """Create a unique, Windows-path-safe slug for a single REST endpoint."""
    raw = slugify(f"{method.lower()}-{path}")
    if len(raw) > max_len:
        short_hash = hashlib.sha1(f"{method}:{path}".encode("utf-8")).hexdigest()[:6]
        raw = f"{raw[:max_len - 7].rstrip('-')}-{short_hash}"
    cand = raw
    n = 2
    while cand in seen:
        cand = f"{raw}-{n}"
        n += 1
    seen.add(cand)
    return cand


def _mdx_cell(text: str) -> str:
    """Escape pipes, braces, and angle brackets for Markdown table cells in MDX v3."""
    s = " ".join(str(text or "").split())
    s = s.replace("|", "\\|").replace("{", "\\{").replace("}", "\\}").replace("<", "&lt;").replace(">", "&gt;")
    return s


def _build_api_source_index_mdx(
    api_source_label: str,
    service_name: str,
    base_path: str,
    total_groups_in_spec: int,
    total_endpoints_in_spec: int,
    spec_method_counts: Counter[str],
    generated_groups: list[dict[str, Any]],
) -> str:
    """Deterministic (0 LLM calls) landing page for Liferay API or Spring Boot API."""
    method_summary = ", ".join(
        f"`{m}`: {spec_method_counts[m]}" for m in HTTP_METHOD_ORDER if spec_method_counts.get(m)
    ) or "—"
    lines = [
        "---",
        f'title: "{api_source_label}"',
        f'sidebar_label: "{api_source_label}"',
        f'description: "Overview and directory of {api_source_label} modules and endpoints."',
        "---",
        "",
        f"This section documents the **{api_source_label}** (`{service_name}`), organized by API module and HTTP method (`GET`, `POST`, `PUT`, `PATCH`, `DELETE`).",
        "",
        "## Summary",
        "",
        "| Property | Value |",
        "| :--- | :--- |",
        f"| Service | {_mdx_cell(service_name)} |",
        f"| Base Path | `{base_path}` |",
        f"| Total API Modules in Specification | {total_groups_in_spec:,} |",
        f"| Documented API Modules | {len(generated_groups):,} |",
        f"| Total Endpoints in Specification | {total_endpoints_in_spec:,} |",
        f"| Endpoints by HTTP Method | {method_summary} |",
        "",
        "## API Modules",
        "",
        "| API Module | Endpoints Documented | HTTP Methods | Overview |",
        "| :--- | ---: | :--- | :--- |",
    ]
    for grp in generated_groups:
        m_counts = ", ".join(
            f"`{m}` ({grp['methods'][m]})" for m in HTTP_METHOD_ORDER if grp["methods"].get(m)
        )
        lines.append(
            f"| {_mdx_cell(grp['tag'])} | {grp['documented_endpoints']} / {grp['total_endpoints']} | {m_counts or '—'} | "
            f"[{_mdx_cell(grp['tag'])} Overview](./{grp['slug']}/{grp['overview_slug']}.mdx) |"
        )
    lines.append("")
    return "\n".join(lines)


def _build_method_overview_mdx(
    api_tag: str,
    api_slug: str,
    overview_slug: str,
    method: str,
    total_method_endpoints: int,
    endpoint_entries: list[dict[str, str]],
) -> str:
    """Deterministic (0 LLM calls) overview page inside endpoints/<method>/<method>-overview.mdx."""
    method_upper = method.upper()
    method_lower = method.lower()
    lines = [
        "---",
        f'id: "{method_lower}-overview"',
        f'title: "{api_tag} — {method_upper} Endpoints"',
        f'sidebar_label: "{method_upper} Overview"',
        "sidebar_position: 1",
        f'description: "Index of {method_upper} endpoints for {api_tag}."',
        "---",
        "",
        f"Back to [{_mdx_cell(api_tag)} Overview](../../{overview_slug}.mdx).",
        "",
        f"- **HTTP Method:** `{method_upper}`",
        f"- **Total `{method_upper}` Endpoints in `{api_tag}`:** {total_method_endpoints}",
        f"- **Documented Below:** {len(endpoint_entries)}",
        "",
        f"## `{method_upper}` Endpoints",
        "",
        "| Endpoint Path | Summary | Documentation |",
        "| :--- | :--- | :--- |",
    ]
    for ep in endpoint_entries:
        safe_path = ep["path"].replace("|", "\\|")
        path_code = f"`{safe_path}`"
        summary = _mdx_cell(ep["summary"][:140] or "Endpoint reference")
        lines.append(f"| {path_code} | {summary} | [View docs](./{ep['slug']}.mdx) |")
    lines.append("")
    return "\n".join(lines)


def _merge_compacted_technical_parts(parts: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge already-compacted (~15-55 KB) technical summaries without holding multiple raw JSONs in RAM."""
    merged_summary: dict[str, Any] = {}
    merged_files_by_lang: dict[str, int] = {}
    merged_modules: dict[str, int] = {}
    merged_extensions: dict[str, dict[str, Any]] = {}
    merged_java_classes: dict[tuple[str, str], dict[str, Any]] = {}
    merged_raw: dict[str, Any] = {}

    for part in parts:
        summary = part.get("summary") or {}
        if summary.get("totalFiles"):
            merged_summary["totalFiles"] = max(merged_summary.get("totalFiles", 0), int(summary["totalFiles"]))
        for lang, cnt in (summary.get("filesByLanguage") or {}).items():
            merged_files_by_lang[lang] = max(merged_files_by_lang.get(lang, 0), int(cnt))
        for mod, cnt in (summary.get("modulesDiscovered") or {}).items():
            merged_modules[mod] = max(merged_modules.get(mod, 0), int(cnt))

        js = summary.get("javaSummary")
        if isinstance(js, dict):
            prev_js = merged_summary.get("javaSummary")
            if not isinstance(prev_js, dict) or (js.get("modules") and not prev_js.get("modules")):
                merged_summary["javaSummary"] = js

        for ext in part.get("client_extensions") or []:
            if isinstance(ext, dict) and ext.get("extensionName"):
                merged_extensions[ext["extensionName"]] = ext

        for cls in part.get("java_classes") or []:
            if isinstance(cls, dict) and cls.get("className"):
                key = (cls.get("module", ""), cls["className"])
                merged_java_classes[key] = cls

        for rk, rv in (part.get("raw_content") or {}).items():
            if not rv:
                continue
            if rk not in merged_raw:
                merged_raw[rk] = rv
            elif isinstance(rv, list) and isinstance(merged_raw[rk], list):
                merged_raw[rk] = merged_raw[rk] + rv
            elif isinstance(rv, dict) and isinstance(merged_raw[rk], dict):
                merged_raw[rk] = {**merged_raw[rk], **rv}

    if merged_files_by_lang:
        merged_summary["filesByLanguage"] = merged_files_by_lang
    if merged_modules:
        merged_summary["modulesDiscovered"] = merged_modules

    return {
        "summary": merged_summary,
        "client_extensions": list(merged_extensions.values()),
        "java_classes": list(merged_java_classes.values()),
        "raw_content": merged_raw,
    }


def _matches_keywords(text: str, keywords: tuple[str, ...]) -> bool:
    low = (text or "").lower()
    return any(kw in low for kw in keywords)


def _slice_technical_for_category(merged: dict[str, Any], cat: str) -> dict[str, Any] | None:
    """Build a focused TechnicalDocItem payload for one output category from the merged compact summary."""
    label, _, keywords = TECHNICAL_CATEGORY_META.get(cat, (cat.title(), f"{cat.title()} documentation.", ()))
    summary = merged.get("summary") or {}
    all_exts = merged.get("client_extensions") or []
    all_classes = merged.get("java_classes") or []
    raw_content = merged.get("raw_content") or {}

    if cat == "architecture":
        return {
            "category": cat,
            "title": f"{label} Overview",
            "summary": summary,
            "client_extensions": all_exts,
            "java_classes": all_classes,
            "raw_content": {
                k: v for k, v in raw_content.items()
                if k in ("pythonServices",)
            },
        }

    java_summary = summary.get("javaSummary") or {}
    filtered_modules = {
        m: stats for m, stats in (java_summary.get("modules") or {}).items()
        if _matches_keywords(m, keywords)
    }
    filtered_classes = [
        c for c in all_classes
        if _matches_keywords(f"{c.get('module', '')} {c.get('packageName', '')} {c.get('className', '')}", keywords)
    ]
    filtered_exts = [
        e for e in all_exts
        if _matches_keywords(e.get("extensionName", ""), keywords)
    ]

    cat_raw: dict[str, Any] = {}
    if cat == "infrastructure":
        if raw_content.get("configurations"):
            cat_raw["configurations"] = raw_content["configurations"]
        if raw_content.get("environmentVariables"):
            cat_raw["environmentVariables"] = raw_content["environmentVariables"]
    elif cat == "authentication":
        if raw_content.get("configurations"):
            auth_cfgs = [c for c in raw_content["configurations"] if _matches_keywords(str(c), keywords)]
            if auth_cfgs:
                cat_raw["configurations"] = auth_cfgs
        if raw_content.get("environmentVariables"):
            auth_envs = {k: v for k, v in raw_content["environmentVariables"].items() if _matches_keywords(k, keywords)}
            if auth_envs:
                cat_raw["environmentVariables"] = auth_envs
    elif cat == "integrations":
        if raw_content.get("pythonServices"):
            cat_raw["pythonServices"] = raw_content["pythonServices"]
    elif cat == "database":
        if raw_content.get("configurations"):
            db_cfgs = [c for c in raw_content["configurations"] if _matches_keywords(str(c), ("jdbc", "db", "sql", "mongo", "redis", "elastic", "data"))]
            if db_cfgs:
                cat_raw["configurations"] = db_cfgs

    if not (filtered_modules or filtered_classes or filtered_exts or cat_raw):
        return None

    cat_summary: dict[str, Any] = {
        "matchedJavaModules": filtered_modules,
        "matchedClientExtensionCount": len(filtered_exts),
    }

    return {
        "category": cat,
        "title": f"{label} Overview",
        "summary": cat_summary,
        "client_extensions": filtered_exts,
        "java_classes": filtered_classes,
        "raw_content": cat_raw,
    }


def _build_api_overview_payload(
    bundle: BackendApiBundle,
    tag: str,
    endpoints: list[Any],
    available_methods: list[str],
) -> dict[str, Any]:
    """Build a compact overview-only payload (Architecture, Configuration, Data) for an API module."""
    method_counts = Counter(ep.method for ep in endpoints)
    schemas: list[str] = []
    sample_paths: list[str] = []
    auth_values = set()
    for ep in endpoints:
        auth_values.add(bool(ep.auth_required))
        if ep.path and len(sample_paths) < 10 and ep.path not in sample_paths:
            sample_paths.append(ep.path)
        for s in (ep.request_body_schema, ep.response_schema):
            if isinstance(s, str) and s.strip() and s not in schemas and len(schemas) < 25:
                schemas.append(s.strip())

    method_links = [
        f"[{m} Overview](./endpoints/{m.lower()}/{m.lower()}-overview.mdx)"
        for m in available_methods
    ]

    return {
        "api_group": tag,
        "service_name": bundle.service_name,
        "version": bundle.version,
        "base_path": bundle.base_path,
        "deployed_as": bundle.deployed_as,
        "structure": bundle.structure,
        "total_endpoints": len(endpoints),
        "methods_breakdown": dict(method_counts.most_common()),
        "method_links": method_links,
        "auth_required": True in auth_values,
        "schemas_referenced": schemas,
        "sample_paths": sample_paths,
    }


_TOP_CAPTURE_CONTAINERS = frozenset({"pages", "login", "forgot-password", "screenshots", "public", "client", "admin"})


def _published_image_name(cand: Path) -> str:
    """Build a collision-free published filename for generic screenshot names (including nested workflow folders)."""
    raw_name = cand.name
    stem_low = cand.stem.lower()
    if (stem_low in GENERIC_IMAGE_STEMS or stem_low.startswith("form-")) and cand.parent.name:
        parent_slug = slugify(cand.parent.name)
        gp_name = cand.parent.parent.name if cand.parent.parent else ""
        if gp_name and gp_name.lower() not in _TOP_CAPTURE_CONTAINERS:
            return f"{slugify(gp_name)}-{parent_slug}-{raw_name}"
        return f"{parent_slug}-{raw_name}"
    return raw_name


class ScreenshotPublisher:
    """Finds a page's screenshot. Copying/blurring it is done later, inside the page's own job."""

    def __init__(self, static_root: Path, portal: str, search_roots: list[Path]) -> None:
        self.static_root = static_root
        self.portal = portal
        self.search_roots = [r for r in search_roots if r]

    def resolve(self, ref: str | None, source_dir: Path | None = None) -> tuple[str | None, Path | None, Path | None]:
        """Return (web_path, source_file, destination_file) without copying anything."""
        candidates: list[Path] = []
        if ref:
            name = PureWindowsPath(ref).name
            candidates.append(Path(ref))
            for root in self.search_roots:
                candidates += [root / ref, root / "screenshots" / name, root / name]
        if source_dir and source_dir.is_dir():
            candidates += sorted(
                (p for p in source_dir.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS),
                key=_natural_sort_key,
            )
        for cand in candidates:
            try:
                if cand.is_file():
                    raw_name = _published_image_name(cand)
                    dest = self.static_root / "img" / self.portal / raw_name
                    return f"/img/{self.portal}/{quote(raw_name)}", cand, dest
            except OSError:
                continue
        return None, None, None

    def resolve_all(self, ref: str | None, source_dir: Path | None = None) -> list[tuple[str, Path, Path]]:
        """Return ALL unique screenshots for a page (main screenshot first, then form-1.png, modal-*.png, etc.)."""
        found: list[tuple[str, Path, Path]] = []
        seen_src: set[Path] = set()
        seen_hashes: set[str] = set()

        def _add(cand: Path) -> None:
            try:
                if not cand.is_file():
                    return
                rp = cand.resolve()
                if rp in seen_src:
                    return
                img_hash = hashlib.sha256(cand.read_bytes()).hexdigest()
                if img_hash in seen_hashes:
                    return
                seen_src.add(rp)
                seen_hashes.add(img_hash)
                raw_name = _published_image_name(cand)
                dest = self.static_root / "img" / self.portal / raw_name
                found.append((f"/img/{self.portal}/{quote(raw_name)}", cand, dest))
            except OSError:
                return

        if ref:
            name = PureWindowsPath(ref).name
            _add(Path(ref))
            for root in self.search_roots:
                for p in (root / ref, root / "screenshots" / name, root / name):
                    _add(p)

        if source_dir and source_dir.is_dir():
            imgs = sorted(
                (p for p in source_dir.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS),
                key=lambda p: (0 if "screenshot" in p.stem.lower() else 1, _natural_sort_key(p)),
            )
            for p in imgs:
                _add(p)
        return found


@dataclass
class ImageSpec:
    src: Path
    dest: Path
    terms: list[str]

    def signature(self) -> str:
        """What the published image depends on: the source bytes and the blur settings."""
        h = hashlib.sha256(self.src.read_bytes())
        h.update(("|".join(self.terms) if REDACT_SCREENSHOTS else "no-redaction").encode("utf-8"))
        return h.hexdigest()


def _materialize_image(spec: ImageSpec) -> None:
    """Save the screenshot to static/img (blurred). If blurring fails nothing unblurred is left behind."""
    try:
        if REDACT_SCREENSHOTS:
            redact_image(spec.src, spec.dest, spec.terms)
        else:
            spec.dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(spec.src, spec.dest)
    except Exception:
        spec.dest.unlink(missing_ok=True)
        raise


@dataclass
class DocJob:
    """One MDX file to generate (a whole page, or one part of a split page)."""
    label: str
    key: str
    target: Path
    payload: dict[str, Any]
    compile_args: dict[str, Any]
    digest: str
    part: tuple[int, int] | None = None
    image: ImageSpec | None = None
    extra_images: list[ImageSpec] = field(default_factory=list)


@dataclass
class DocGroup:
    """All parts of one source document (used to clean up parts that no longer exist)."""
    base_key: str
    target_dir: Path
    slug: str
    total: int
    keys: list[str] = field(default_factory=list)



def _reading_paths(section_links: list[tuple[str, str, str]]) -> list[tuple[str, str, str]]:
    """(goal, section title, link) rows for the summary page; only sections that exist are listed."""
    goals = {
        "Architecture Overview": "Understand the whole system and how its parts fit together",
        "Data Architecture": "Find out which data the system owns and how it is read and written",
        "Authentication Overview": "Follow how a user or service signs in and how access is enforced",
        "Integrations Overview": "See which external systems the platform talks to and why",
        "Infrastructure Overview": "Learn what runs where and how the running units connect",
    }
    rows = [(goals[t], t, l) for t, _d, l in section_links if t in goals]
    for t, _d, l in section_links:
        if t in goals:
            continue
        if t.startswith("Module"):
            rows.append(("Work on backend services and REST APIs", t, l))
        elif "Client" in t:
            rows.append(("Work on the single-page frontend applications and the endpoints they call", t, l))
        elif "Fragment" in t:
            rows.append(("Work on page fragments and see which backend APIs they use", t, l))
    return rows


def _docs_map_diagram(section_links: list[tuple[str, str, str]]) -> str:
    """Themed map of how the technical documentation sections relate (deterministic)."""
    names = {t: l for t, _d, l in section_links}
    d: list[str] = ['A["Architecture Overview"]:::subject']
    ids: dict[str, str] = {}
    for i, (t, _d2, _l) in enumerate(section_links):
        if t == "Architecture Overview":
            continue
        ids[t] = f"S{i}"
        cls = "soft"
        d.append(f'S{i}["{t}"]:::{cls}')
    cross = [t for t in ids if t in ("Data Architecture", "Authentication Overview", "Integrations Overview", "Infrastructure Overview")]
    units = [t for t in ids if t not in cross]
    for t in cross:
        d.append(f'A -->|"explains across all units"| {ids[t]}')
    for t in units:
        d.append(f'A -->|"zooms into"| {ids[t]}')
    ce = next((t for t in units if "Client" in t), None)
    fr = next((t for t in units if "Fragment" in t), None)
    mo = next((t for t in units if t.startswith("Module")), None)
    if ce and mo:
        d.append(f'{ids[ce]} -->|"calls REST endpoints served by"| {ids[mo]}')
    if fr and mo:
        d.append(f'{ids[fr]} -->|"calls REST endpoints served by"| {ids[mo]}')
    return themed_flowchart(d, "TD")


def _group_map_diagram(label: str, groups: dict[str, list[str]], cap: int = 6) -> str:
    """Themed map of a section: one box per group with its first items (deterministic)."""
    d: list[str] = [f'ROOT["{label}"]:::subject']
    for gi, (g, items) in enumerate(sorted(groups.items())):
        d.append(f'G{gi}["{g} ({len(items)})"]:::soft')
        d.append(f"ROOT --> G{gi}")
        for ii, it in enumerate(sorted(items)[:cap]):
            nm = it.replace('"', "'")
            d.append(f'G{gi}_{ii}["{nm}"]:::ext')
            d.append(f"G{gi} --> G{gi}_{ii}")
        if cap and len(items) > cap:
            d.append(f'G{gi}_m["+ {len(items) - cap} more"]:::ext')
            d.append(f"G{gi} -.-> G{gi}_m")
    return themed_flowchart(d, "LR")


def _build_technical_summary_mdx(
    repo_raw: dict[str, Any],
    section_links: list[tuple[str, str, str]],
    repo_file: str = "repository-analysis.json",
    frag_overview: dict[str, Any] | None = None,
) -> str:
    """Deterministic 0-LLM Technical Documentation Summary MDX.

    The inventory table is driven by the file's own `repositorySummary`: one row per key (key name -> label,
    value -> count). Each row's source folder(s) and analysis file(s) are taken from the
    `detailedAnalysisReferences` entries whose `analysisSummary` carries the same key. Nothing is counted here.
    """
    repo_info = repo_raw.get("repositoryInfo") or {}
    fd = repo_raw.get("fileDiscovery") or {}
    counts = fd.get("fileCountsByType") or {}
    refs = [r for r in (repo_raw.get("detailedAnalysisReferences") or []) if isinstance(r, dict)]
    rep_sum = repo_raw.get("repositorySummary") if isinstance(repo_raw.get("repositorySummary"), dict) else {}

    repo_name = str(repo_info.get("repositoryName") or "this repository")
    root_folder = str(repo_info.get("repositoryPath") or "./")
    total_files = rep_sum.get("totalFiles") or fd.get("totalFiles") or sum(
        int(v) for v in counts.values() if isinstance(v, (int, float))
    )

    def _is_count(v: Any) -> bool:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and v != 0

    def _where(key: str) -> tuple[list[str], list[str]]:
        folders: list[str] = []
        files: list[str] = []
        for r in refs:
            if key in (r.get("analysisSummary") or {}):
                for f in r.get("sourceFolders") or []:
                    cell = f"{str(f).strip('/')}/"
                    if cell not in folders:
                        folders.append(cell)
                out = str(r.get("outputFile") or "")
                if out and out not in files:
                    files.append(out)
        return folders, files

    rows: list[tuple[str, Any, list[str], list[str]]] = []
    frag_cols = (frag_overview or {}).get("collections") or []
    frag_folder = f"{str((frag_overview or {}).get('sourceFolder') or '').strip('/')}/" if frag_overview else ""
    if rep_sum:
        for key, val in rep_sum.items():
            if _is_count(val):
                folders, files = _where(key)
                # A source-file count that includes the fragments folder mixes files with fragments: it is replaced
                # by the real fragment count below.
                if frag_cols and "file" in key.lower() and frag_folder in folders:
                    continue
                rows.append((_camel_label(key), val, folders or [root_folder], files or [repo_file]))
        if frag_cols:
            n_frag = sum(len(c.get("fragments") or []) for c in frag_cols)
            frag_src = str((frag_overview or {}).get("sourceFile") or "")
            rows.append((str((frag_overview or {}).get("title") or "Fragments"), n_frag, [frag_folder],
                         [frag_src] if frag_src else [repo_file]))
    else:                                               # no repositorySummary: use each detail file's own summary keys
        if total_files:
            rows.append(("Total Files", total_files, [root_folder], [repo_file]))
        for r in refs:
            group = _camel_label(str(r.get("groupName") or ""))
            for key, val in (r.get("analysisSummary") or {}).items():
                if _is_count(val):
                    folders, files = _where(key)
                    rows.append((f"{group}: {_camel_label(key)}" if group else _camel_label(key), val,
                                 [f"{str(f).strip('/')}/" for f in (r.get("sourceFolders") or [])] or [root_folder],
                                 [str(r.get("outputFile") or repo_file)]))

    def _cell(items: list[str]) -> str:
        return ", ".join(f"`{_mdx_cell(i)}`" for i in items)

    def _num(v: Any) -> str:
        return f"{v:,}" if isinstance(v, int) else _mdx_cell(str(v))

    lines = [
        "---",
        'title: "Technical Documentation Summary"',
        'sidebar_label: "Summary"',
        "sidebar_position: 1",
        f"description: {json.dumps(f'Repository-wide technical inventory and drill-down index for {repo_name}.', ensure_ascii=False)}",
        "---",
        "",
        "## Scope",
        "",
        f"This documentation explains how **`{_mdx_cell(repo_name)}`** is designed: what its parts are responsible for, how requests and data flow between them, "
        "how users are authenticated, what runs in the deployment platform, and how services connect.",
        "",
        "It is written for engineers who are new to the system. It starts with the whole (the architecture and the concerns that cut across every part: "
        "data, authentication, integrations and infrastructure) and then zooms into the three kinds of unit the repository is made of: backend modules, "
        "client extensions and fragments. Every unit page ends with a generated section that shows what the unit depends on, what depends on it, and which "
        "backend endpoints it calls and which module serves them, so you can follow a request from the screen down to the service that answers it.",
        "",
        "## How the Documentation Fits Together",
        "",
        "The map below shows how the sections relate. Start at the architecture overview, follow an arrow to the area you are working in, "
        "and use the links at the bottom of each page to move sideways to its neighbours.",
        "",
        _docs_map_diagram(section_links),
        "",
        "## Reading Paths",
        "",
        "| If you want to... | Start with |",
        "| :--- | :--- |",
        *[f"| {goal} | [{t}]({l}) |" for goal, t, l in _reading_paths(section_links)],
        "",
        "## Repository Inventory Summary",
        "",
        "The table below shows what the analysis covers, so you know how much of the repository each section is based on.",
        "",
    ]
    if total_files:
        lines += [f"Repository **`{_mdx_cell(repo_name)}`** contains **{int(total_files):,}** total files, analyzed across the sections listed below.", ""]
    else:
        lines += [f"Repository **`{_mdx_cell(repo_name)}`** is analyzed across the sections listed below.", ""]
    lines += [
        "| Component / Metric | Count | Source Folder(s) | Analysis Source |",
        "| :--- | ---: | :--- | :--- |",
    ]
    for label, val, folders, files in rows:
        lines.append(f"| **{_mdx_cell(label)}** | {_num(val)} | {_cell(folders)} | {_cell(files)} |")

    if counts:
        lines += [
            "",
            "## File Classification by Type",
            "",
            "| File Type | Total Files |",
            "| :--- | ---: |",
        ]
        for ftype, cnt in sorted(counts.items(), key=lambda kv: (-int(kv[1]), str(kv[0]))):
            lines.append(f"| `{ftype}` | {int(cnt):,} |")

    lines += [
        "",
        "## Technical Documentation Sections",
        "",
        "| Section | Coverage | Link |",
        "| :--- | :--- | :--- |",
    ]
    for title, desc, rel_link in section_links:
        lines.append(f"| **{title}** | {desc} | [Open {title}]({rel_link}) |")

    lines.append("")
    return "\n".join(lines)


def _build_inventory_readme(
    repo_raw: dict[str, Any],
    mod_overview: dict[str, Any] | None,
    cx_overview: dict[str, Any] | None,
    frag_overview: dict[str, Any] | None,
) -> str:
    """Deterministic 0-LLM `README.md` holding the workspace inventory (modules, extensions, fragments, file types).

    This is the list that used to clutter the documentation. It is built only from the analysis data.
    """
    repo_info = repo_raw.get("repositoryInfo") or {}
    fd = repo_raw.get("fileDiscovery") or {}
    counts = fd.get("fileCountsByType") or {}
    repo_name = str(repo_info.get("repositoryName") or "Repository")
    lines = [
        f"# {_mdx_cell(repo_name)}: workspace inventory",
        "",
        "Generated from the code analysis. For how the system works (architecture, data, authentication, infrastructure), "
        "read the technical documentation site; this file only lists what is in the workspace.",
        "",
    ]
    total_files = fd.get("totalFiles") or sum(int(v) for v in counts.values() if isinstance(v, (int, float)))
    if total_files:
        lines += [f"Total analyzed files: **{int(total_files):,}**", ""]

    mods = (mod_overview or {}).get("modules") or []
    if mods:
        lines += ["## Modules", "", "| Module | Group | Depends on |", "| :--- | :--- | :--- |"]
        for m in mods:
            deps = ", ".join(f"`{_mdx_cell(d)}`" for d in (m.get("dependsOn") or [])[:6]) or "-"
            lines.append(f"| `{_mdx_cell(m['name'])}` | `{_mdx_cell(m['domain'])}` | {deps} |")
        lines.append("")

    exts = (cx_overview or {}).get("clientExtensions") or []
    if exts:
        lines += ["## Client extensions", "", "| Extension | Group | Type(s) |", "| :--- | :--- | :--- |"]
        for e in exts:
            types = ", ".join(f"`{_mdx_cell(t)}`" for t in (e.get("types") or [])) or "-"
            lines.append(f"| `{_mdx_cell(e['name'])}` | `{_mdx_cell(e['domain'])}` | {types} |")
        lines.append("")

    cols = (frag_overview or {}).get("collections") or []
    if cols:
        total_frags = sum(len(c.get("fragments") or []) for c in cols)
        lines += [
            "## Fragments",
            "",
            f"{total_frags} fragments in {len(cols)} groups.",
            "",
            "| Group | Fragments |",
            "| :--- | ---: |",
        ]
        for c in cols:
            lines.append(f"| `{_mdx_cell(c['collection'])}` | {len(c.get('fragments') or [])} |")
        lines.append("")

    if counts:
        lines += ["## File types", "", "| File type | Files |", "| :--- | ---: |"]
        for ftype, cnt in sorted(counts.items(), key=lambda kv: (-int(kv[1]), str(kv[0]))):
            lines.append(f"| `{_mdx_cell(str(ftype))}` | {int(cnt):,} |")
        lines.append("")
    return "\n".join(lines)


_V2_SUBSYSTEM_SPECS: list[tuple[str, str, str, tuple[str, ...]]] = [
    (
        "database",
        "Data Architecture",
        "Data stores, data model, ownership, and how data is read, written, indexed, and migrated.",
        ("datalake", "database", "db", "sql", "schema", "object", "entity", "persistence", "query", "search", "index", "storage", "table", "repository", "migration"),
    ),
    (
        "authentication",
        "Authentication Overview",
        "How users and services sign in, how tokens and sessions are validated, and how roles are enforced.",
        ("login", "auth", "oauth", "sso", "saml", "jwt", "token", "session", "identity", "security", "permission", "role", "captcha", "password", "user-management"),
    ),
    (
        "integrations",
        "Integrations Overview",
        "External systems the platform integrates with, what triggers each integration, and what data is exchanged.",
        ("enrichment", "integration", "webhook", "headless", "rest", "api", "commerce", "billing", "invoice", "notification", "email", "mail", "cloud", "storage", "assistant"),
    ),
    (
        "infrastructure",
        "Infrastructure Overview",
        "What runs in the deployment platform, how services connect, how configuration is delivered, and where to find logs.",
        ("config", "docker", "gradle", "build", "log", "override", "provisioning", "analytics", "deploy", "env", "search", "theme"),
    ),
]


def _build_v2_subsystem_slice(
    cat: str,
    title: str,
    keywords: tuple[str, ...],
    repo_compact: dict[str, Any],
    mod_overview: dict[str, Any] | None,
    cx_overview: dict[str, Any] | None,
    facts: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a focused cross-cutting payload (data, authentication, integrations, infrastructure).

    The payload is evidence for an architecture explanation, not an inventory: related units are passed with their
    purpose-bearing attributes only, and the infrastructure page gets NO module or extension list at all (modules are
    documented on their own pages).
    """
    keywords = tuple(keywords) + TECH_EXTRA_KEYWORDS.get(cat, ())

    def _matches(obj: Any) -> bool:
        blob = str(obj).lower()
        return any(kw in blob for kw in keywords)

    matched_mods = [m for m in ((mod_overview or {}).get("modules") or []) if _matches(m)][:40]
    matched_cxs = [c for c in ((cx_overview or {}).get("clientExtensions") or []) if _matches(c)][:40]
    matched_cfgs = [c for c in (repo_compact.get("configurationFiles") or []) if _matches(c)]
    if cat == "infrastructure" and facts:
        # build tooling (eslint, vite, dotenv ...) matched the loose keywords but is not runtime infrastructure
        bad_names = tuple(facts.get("infraExcludePatterns") or ())
        bad_paths = tuple(facts.get("infraExcludeMarkers") or ())
        matched_cfgs = [c for c in matched_cfgs
                        if not any(b in str(c.get("filePath", "")).lower() for b in bad_names + bad_paths)]
    matched_cfgs = matched_cfgs[:25]
    matched_pkgs = [p for p in (repo_compact.get("sharedPackages") or []) if _matches(p)]

    payload: dict[str, Any] = {
        "title": title,
        "category": cat,
        "repositoryName": (repo_compact.get("repositoryInfo") or {}).get("repositoryName", ""),
    }
    if cat != "infrastructure":
        if matched_mods:
            payload["relatedModules"] = [
                {**{k: m[k] for k in ("module", "domain", "apiContracts", "externalFrameworks", "dependsOn") if m.get(k)},
                 "page": f"./modules/{m.get('path', m.get('slug'))}.mdx"}
                for m in matched_mods
            ]
        if matched_cxs:
            payload["relatedFrontendUnits"] = [
                {**{k: c[k] for k in ("extensionName", "domain", "types", "externalDependencies") if c.get(k)},
                 "page": f"./client-extensions/{c.get('path', c.get('slug'))}.mdx"}
                for c in matched_cxs
            ]
        if matched_pkgs:
            payload["sharedPackages"] = matched_pkgs
    else:
        # Evidence for connectivity: which external systems and frameworks the code talks to, not which modules exist.
        external: set[str] = set()
        for m in (mod_overview or {}).get("modules") or []:
            external.update(str(x) for x in (m.get("externalFrameworks") or []))
        for c in (cx_overview or {}).get("clientExtensions") or []:
            external.update(str(x) for x in (c.get("externalDependencies") or []))
        if external:
            payload["externalSystemsAndFrameworksSeen"] = sorted(external)[:40]
        if repo_compact.get("gradleAnalysis"):
            payload["buildAnalysis"] = repo_compact["gradleAnalysis"]
    if matched_cfgs:
        payload["configurationFiles"] = matched_cfgs
    # verified links the model may use inline (relative to the technical folder root)
    links = [{"label": t, "target": l} for t, _d, l in (repo_compact.get("sectionGuide") and
             [(x["section"], x["covers"], x["target"]) for x in repo_compact["sectionGuide"]] or [])]
    for m in payload.get("relatedModules") or []:
        links.append({"label": str(m["module"]).rsplit("/", 1)[-1], "target": m["page"]})
    for c in payload.get("relatedFrontendUnits") or []:
        links.append({"label": str(c["extensionName"]).rsplit("/", 1)[-1], "target": c["page"]})
    payload["links"] = links
    if facts:
        payload["verifiedFacts"] = compact_facts_for_model(cat, facts)
    return payload


def _camel_label(key: str) -> str:
    """`totalModules` -> `Total Modules` (split camelCase; the key name is the only source of the label)."""
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", str(key)).replace("_", " ").replace("-", " ").split()
    return " ".join(w[:1].upper() + w[1:] for w in words)


def _label_from_file(path: Path) -> str:
    stem = path.stem[: -len("-analysis")] if path.stem.endswith("-analysis") else path.stem
    return " ".join(w.capitalize() for w in re.split(r"[-_\s]+", stem) if w)


def _frontmatter(title: str, description: str, position: int = 1) -> list[str]:
    return [
        "---",
        f"title: {json.dumps(title, ensure_ascii=False)}",
        f"sidebar_label: {json.dumps(title, ensure_ascii=False)}",
        f"sidebar_position: {position}",
        f"description: {json.dumps(description, ensure_ascii=False)}",
        "---",
        "",
    ]


def _summary_lines(overview: dict[str, Any]) -> list[str]:
    """Summary table for a section directory page.

    Headline numbers come from the file's own `analysisSummary` (one row per non-zero key, labelled from the key
    name). For the fragments section, source-file counts are left out and the number of actual fragments (and groups)
    is shown instead, because a fragment is the unit a reader cares about, not the files inside it.
    """
    is_frag = overview.get("category") == "fragments-overview"
    src = overview.get("sourceFile") or (f"{overview.get('groupName')}-analysis.json" if overview.get("groupName") else "")
    lines = ["## Summary", "", "| Property | Value |", "| :--- | :--- |"]
    if src:
        lines.append(f"| Source Analysis File | `{src}` |")
    if is_frag:
        cols = overview.get("collections") or []
        lines.append(f"| Fragment Groups | {len(cols):,} |")
        lines.append(f"| Total Fragments | {sum(len(c.get('fragments') or []) for c in cols):,} |")
    for key, val in (overview.get("analysisSummary") or {}).items():
        if isinstance(val, bool) or val in (None, "", 0):
            continue
        if is_frag and ("file" in key.lower() or "collection" in key.lower()):
            continue
        if isinstance(val, int):
            shown = f"{val:,}"
        elif isinstance(val, (float, str)):
            shown = _mdx_cell(str(val))
        else:
            continue
        lines.append(f"| {_camel_label(key)} | {shown} |")
    lines.append("")
    return lines


def _intro_line(overview: dict[str, Any], what: str) -> str:
    folder = overview.get("sourceFolder") or overview.get("groupName") or ""
    where = f" in `{folder}/`" if folder else ""
    return (f"This section lists every {what} analyzed{where}. Each one has its own page explaining what it does, "
            "when it runs, and what it depends on.")


def _build_modules_index_mdx(mod_overview: dict[str, Any]) -> str:
    """Deterministic 0-LLM directory of the modules section: the full list, with dependencies and configuration."""
    modules = mod_overview.get("modules") or []
    label = mod_overview.get("title") or "Modules"
    lines = _frontmatter(label, f"Directory of every item in {label}, with class counts, dependencies, configuration files, and links.")
    lines += [_intro_line(mod_overview, "module"), ""]
    groups: dict[str, list[str]] = {}
    for m in modules:
        groups.setdefault(str(m.get("domain") or "general"), []).append(m["name"])
    if groups:
        lines += [
            "Modules are the backend of the platform: server-side components that are built and deployed into the host runtime. "
            "They are grouped below by the folder (business area) they live in. A module page explains what the module is responsible for, "
            "how its main classes work together, when it runs, and which other modules and frontend units are connected to it.",
            "",
            _group_map_diagram(label, groups),
            "",
        ]
    lines += _summary_lines(mod_overview)
    lines += [
        f"## {label}",
        "",
        "| Module | Group | Classes (Custom / Generated) | Depends on | Configuration Files | Details |",
        "| :--- | :--- | ---: | :--- | :--- | :--- |",
    ]
    for m in modules:
        cfgs = ", ".join(f"`{_mdx_cell(c)}`" for c in (m.get("configFiles") or [])[:4]) or "—"
        deps = ", ".join(f"`{_mdx_cell(str(d).rsplit('/', 1)[-1])}`" for d in (m.get("dependsOn") or [])[:5]) or "—"
        lines.append(
            f"| `{_mdx_cell(m['name'])}` | `{_mdx_cell(m['domain'])}` | {m['customClasses']} / {m['generatedClasses']} | {deps} | {cfgs} | "
            f"[{_mdx_cell(m['name'])}](./{m.get('path', m['slug'])}.mdx) |"
        )
    lines.append("")
    return "\n".join(lines)


def _build_client_extensions_index_mdx(cx_overview: dict[str, Any]) -> str:
    """Deterministic 0-LLM directory of the client-extensions section: the full list, with types and API counts."""
    exts = cx_overview.get("clientExtensions") or []
    label = cx_overview.get("title") or "Client Extensions"
    lines = _frontmatter(label, f"Directory of every item in {label}, with configuration types, frontend counts, and links.")
    lines += [_intro_line(cx_overview, "extension"), ""]
    cgroups: dict[str, list[str]] = {}
    for e in exts:
        cgroups.setdefault(str(e.get("domain") or "general"), []).append(e["name"])
    if cgroups:
        lines += [
            "Client extensions are the frontend and automation units that run on top of the host platform: single-page applications mounted as custom "
            "elements, global scripts and styles, batch imports and site initializers. Each one is described below by group. Frontend extensions call "
            "backend REST endpoints; the page of each extension shows which endpoint is served by which module and links to that module's page.",
            "",
            _group_map_diagram(label, cgroups),
            "",
        ]
    lines += _summary_lines(cx_overview)
    lines += [
        f"## {label}",
        "",
        "| Extension | Group | Type(s) | Frontend Files / APIs | Details |",
        "| :--- | :--- | :--- | ---: | :--- |",
    ]
    for e in exts:
        types = ", ".join(f"`{_mdx_cell(t)}`" for t in (e.get("types") or [])) or "—"
        lines.append(
            f"| `{_mdx_cell(e['name'])}` | `{_mdx_cell(e['domain'])}` | {types} | {e['frontendFileCount']} files / {e['apiEndpointCount']} APIs | "
            f"[{_mdx_cell(e['name'])}](./{e.get('path', e['slug'])}.mdx) |"
        )
    lines.append("")
    return "\n".join(lines)


def _build_fragments_index_mdx(frag_overview: dict[str, Any]) -> str:
    """Deterministic 0-LLM directory of the fragments section: every group with fragment, file and API counts."""
    cols = frag_overview.get("collections") or []
    label = frag_overview.get("title") or "Fragments"
    lines = _frontmatter(label, f"Directory of every group in {label}, with fragment counts, source files, API integrations, and links.")
    lines += [_intro_line(frag_overview, "group"), ""]
    fgroups = {str(c["collection"]): [""] * len(c.get("fragments") or []) for c in cols}
    if fgroups:
        lines += [
            "Fragments are reusable page building blocks (markup, style and script) that are placed on pages of the host platform. They are grouped "
            "into collections by purpose. A fragment page explains what the fragment shows, when it renders, and which backend endpoints it calls.",
            "",
            _group_map_diagram(label, fgroups, cap=0),
            "",
        ]
    lines += _summary_lines(frag_overview)
    lines += [
        "## Groups",
        "",
        "| Group | Fragments | Source Files | API-Calling Files | Details |",
        "| :--- | ---: | ---: | ---: | :--- |",
    ]
    for c in cols:
        lines.append(
            f"| `{_mdx_cell(c['collection'])}` | {len(c.get('fragments') or [])} | {c['analyzedJsFiles']} | {c['apiCallingFiles']} | "
            f"[{_mdx_cell(c['collection'])}](./{c.get('path') or c['slug'] + '/index'}.mdx) |"
        )
    lines.append("")
    return "\n".join(lines)


def _dir_label(slug: str) -> str:
    return slug.replace("-", " ").replace("_", " ").strip().title() or slug


def _build_fragment_collection_index_mdx(col: dict[str, Any]) -> str:
    """Deterministic 0-LLM directory page for a group that is split into several pages."""
    name = str(col.get("collection") or "")
    frags = col.get("fragments") or []
    lines = _frontmatter(name, f"Directory of the fragments in {name}, with file counts, API-calling files, and links.")
    lines += [
        f"This group contains **{len(frags)}** fragments across **{col.get('analyzedJsFiles', 0)}** source files "
        f"({col.get('apiCallingFiles', 0)} of them call backend APIs).",
        "",
        "## Fragments",
        "",
        "| Fragment | Files | API-Calling Files | Documentation |",
        "| :--- | ---: | ---: | :--- |",
    ]
    for f in frags:
        page = f.get("page") or "index"
        lines.append(f"| `{_mdx_cell(f['name'])}` | {f['files']} | {f['apiCallingFiles']} | [{_mdx_cell(f['name'])}](./{page}.mdx) |")
    lines.append("")
    return "\n".join(lines)


def _build_fragment_dir_index_mdx(spec: dict[str, Any]) -> str:
    """Deterministic 0-LLM directory page for one folder of the fragment tree."""
    title = str(spec.get("title") or "")
    rows = spec.get("rows") or []
    st = spec.get("stats") or {}
    lines = _frontmatter(title, f"Directory of the fragments in {title}, with type, file count, analysis status, and links.", 1)
    lines += [
        f"This folder contains **{st.get('leaves', 0)}** fragments, **{st.get('analyzed', 0)}** of which have analyzed logic "
        f"({st.get('api', 0)} source files call backend APIs).",
        "",
        "## Contents",
        "",
        "| Name | Type | Fragments | Files in Folder | Analyzed Logic | Details |",
        "| :--- | :--- | ---: | ---: | :--- | :--- |",
    ]
    for r in rows:
        if r.get("kind") == "group":
            lines.append(f"| `{_mdx_cell(r['name'])}` | group | {r.get('leaves', 0)} | — | {r.get('analyzed', 0)} of {r.get('leaves', 0)} | "
                         f"[{_mdx_cell(r['name'])}](./{r['page']}) |")
        else:
            lines.append(f"| `{_mdx_cell(r['name'])}` | {_mdx_cell(r.get('kind') or 'fragment')} | 1 | {r.get('files', 0)} | "
                         f"{'Yes' if r.get('analyzed') else 'No'} | [{_mdx_cell(r['name'])}](./{r['page']}) |")
    lines.append("")
    return "\n".join(lines)


def _build_static_fragment_mdx(spec: dict[str, Any]) -> str:
    """0-LLM page for a leaf with no analyzed logic: an honest explanation built only from the hierarchy metadata,
    followed by the same 'How this page connects' section as every other technical unit page."""
    title = str(spec.get("title") or spec.get("name") or "")
    lines = _frontmatter(title, static_fragment_description(spec), int(spec.get("position") or 2))
    body = build_static_fragment_body(spec)
    connections = render_connections_section(title, spec)
    mdx = "\n".join(lines) + "\n" + body.rstrip() + "\n" + (connections + "\n" if connections else "")
    return theme_mermaid_blocks(move_scope_section_last(mdx))


_PORTAL_LINK_ALIASES: dict[str, str] = {
    "small & micro businesses": "small businesses",
    "small and micro businesses": "small businesses",
    "lead finder": "lead prospector",
}


def _build_title_to_rel_map(planned_docs: list[Any]) -> dict[str, str]:
    """Map normalized doc/entity titles to their primary rel_doc_path for deterministic cross-linking."""
    mapping: dict[str, str] = {}
    for d in planned_docs:
        t_key = " ".join((d.title or "").lower().split())
        if t_key and t_key not in ("home", "welcome", "overview"):
            mapping.setdefault(t_key, d.rel_doc_path)
        if d.category_label:
            c_key = " ".join(d.category_label.lower().split())
            if c_key and c_key not in ("home", "welcome", "explore", "data", "about", "resources", "features", "solutions for", "pricing", "dashboard", "getting started"):
                mapping.setdefault(c_key, d.rel_doc_path)
    return mapping


def _autolink_bold_portal_mentions(
    mdx: str,
    from_rel_path: str,
    title_to_rel: dict[str, str],
    all_rel_paths: set[str] | None = None,
) -> str:
    """Deterministically link unlinked bold bullet lead-ins (e.g. `- **Statistics**:` or `- **Offices**:`)
    to their matching portal MDX page, preferring same-folder sibling tabs first, without touching frontmatter,
    code blocks, or already-linked items."""
    if not mdx or not title_to_rel:
        return mdx
    from_dir = from_rel_path.rsplit("/", 1)[0] if "/" in from_rel_path else ""
    lines = mdx.splitlines(keepends=True)
    in_frontmatter = False
    in_code = False
    out: list[str] = []
    bullet_re = re.compile(r"^(\s*[-*]\s+)\*\*([^*\[\]]+?)\*\*(\s*:)")

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if idx == 0 and stripped == "---":
            in_frontmatter = True
            out.append(line)
            continue
        if in_frontmatter:
            if stripped == "---":
                in_frontmatter = False
            out.append(line)
            continue
        if stripped.startswith("```"):
            in_code = not in_code
            out.append(line)
            continue
        if in_code:
            out.append(line)
            continue

        m = bullet_re.match(line)
        if m:
            prefix, raw_label, colon = m.group(1), m.group(2).strip(), m.group(3)
            norm_lbl = " ".join(raw_label.lower().split())
            lookup = _PORTAL_LINK_ALIASES.get(norm_lbl, norm_lbl)
            # 1. Prefer a same-folder sibling tab (e.g. vendor-detail/statistics.mdx, vendor-detail/contracts.mdx)
            target_rel = None
            if from_dir and all_rel_paths:
                sib_cand = f"{from_dir}/{slugify(raw_label)}.mdx"
                if sib_cand in all_rel_paths and sib_cand != from_rel_path:
                    target_rel = sib_cand
            if not target_rel:
                target_rel = title_to_rel.get(lookup)
            if target_rel and target_rel != from_rel_path:
                rel_href = compute_relative_doc_link(from_rel_path, target_rel)
                line = f"{prefix}**[{raw_label}]({rel_href})**{colon}{line[m.end():]}"
        out.append(line)
    return "".join(out)


class DocumentationPipeline:
    def __init__(
        self,
        docs_root: Path,
        static_root: Path,
        manifest_path: Path,
        compiler: GeminiMdxCompiler,
        force_rebuild: bool = False,
        with_frontmatter: bool = True,
        limit: int = 0,
        only_missing: bool = False,
    ) -> None:
        self.docs_root = docs_root
        self.static_root = static_root
        self.manifest_path = manifest_path
        self.compiler = compiler
        self.force_rebuild = force_rebuild
        self.with_frontmatter = with_frontmatter
        self.limit = limit
        self.only_missing = only_missing
        self.manifest: dict[str, str] = self._load_manifest()
        self.generated_files: list[str] = []
        # filled by the technical run: extracted facts, generated tables per job key, and the page root
        self.tech_facts: dict[str, Any] | None = None
        self._reference_mdx: dict[str, str] = {}
        self.tech_out_root: Path | None = None
        self.tech_expected: dict[str, list[str]] = {}
        self.skipped_files: list[str] = []
        self.failures: list[str] = []
        self.failure_details: list[dict[str, str]] = []
        self.failed_keys: set[str] = set()
        self._jobs: list[DocJob] = []
        self._groups: list[DocGroup] = []
        self._fatal: FatalLLMError | None = None
        self._ocr_sem = asyncio.Semaphore(OCR_CONCURRENCY)
        self._liferay_api_planned: Counter[str] = Counter()
        self._frontend_title_to_rel: dict[str, str] = {}
        self._frontend_all_rel_paths: set[str] = set()
        self.project_dir: Path | None = None

    # ------------------------------------------------------------------ manifest
    def _load_manifest(self) -> dict[str, str]:
        if self.manifest_path.exists():
            try:
                return json.loads(self.manifest_path.read_text(encoding="utf-8-sig"))
            except Exception:
                pass
        return {}

    def save_manifest(self) -> None:
        atomic_write_text(self.manifest_path, json.dumps(self.manifest, indent=2, sort_keys=True) + "\n")

    def _limit_reached(self) -> bool:
        return bool(self.limit) and len(self._jobs) >= self.limit

    def _record_failure(self, label: str, exc: BaseException, key: str | None = None) -> None:
        self.failures.append(f"{label}: {exc}")
        self.failure_details.append({"file": label, "reason": str(exc)[:500]})
        if key:
            self.failed_keys.add(key)
        logger.error("FAILED %s: %s", label, str(exc)[:300])

    def _portal_dirs(self, portal: str) -> tuple[Path, Path, str]:
        """Return (portal_root_dir, user_guide_dir, user_guide_label) matching the target docs layout."""
        root_name, guide_sub, guide_label = PORTAL_OUTPUT_DIRS.get(
            portal, (f"{portal}-documentation", "user-guide", "User Guide")
        )
        root_dir = self.docs_root / root_name
        return root_dir, root_dir / guide_sub, guide_label

    def _ensure_admin_developer_docs_dir(self) -> Path:
        """Ensure admin-documentation/ and admin-documentation/developer-docs/ exist."""
        admin_docs_dir, _, _ = self._portal_dirs("admin")
        write_docusaurus_category_json(
            admin_docs_dir,
            PORTAL_DISPLAY_NAMES["admin"],
            PORTAL_SIDEBAR_POSITIONS["admin"],
            "Admin portal guides and internal developer documentation.",
        )
        dev_docs_dir = admin_docs_dir / "developer-docs"
        write_docusaurus_category_json(
            dev_docs_dir,
            "Developer Documentation",
            2,
            "Internal system architecture, APIs, and technical documentation.",
        )
        return dev_docs_dir

    # ------------------------------------------------------------------ planning (ordered, no LLM calls)
    def _queue_single_job(
        self,
        *,
        key: str,
        target: Path,
        doc_id: str,
        title: str,
        position: int,
        payload: dict[str, Any],
        doc_kind: str,
        label: str,
        section_mode: str = "full",
        part: tuple[int, int] | None = None,
        image: ImageSpec | None = None,
        extra_images: list[ImageSpec] | None = None,
    ) -> None:
        all_imgs = ([image] if image else []) + list(extra_images or [])
        image_sig = "|".join(im.signature() for im in all_imgs)
        digest = compute_sha256({
            "payload": payload,
            "part": list(part) if part else [1, 1],
            "section_mode": section_mode,
            "image": image_sig if image else "",
            "mode": self.compiler.mode_label,
            "prompt": PROMPT_VERSION,
            "frontmatter": self.with_frontmatter,
            # technical pages are also invalidated when the technical prompt text changes
            **({"tech_prompt": compute_sha256(TECHNICAL_SYSTEM_PROMPT)[:16]} if doc_kind == "technical" else {}),
        })
        if self.only_missing and not self.force_rebuild and target.exists():
            for im in all_imgs:
                if not im.dest.exists():
                    try:
                        _materialize_image(im)
                    except Exception as exc:
                        logger.warning("Failed to materialize screenshot %s: %s", im.dest.name, exc)
            # Auto-heal stale screenshot filename and frontmatter title/sidebar_label in skipped MDX (0 LLM calls)
            shots = payload.get("screenshots") or []
            if doc_kind == "frontend":
                try:
                    existing = target.read_text(encoding="utf-8")
                    healed = existing
                    if shots and shots[0] not in healed and re.search(r"!\[[^\]]*\]\(/img/[^)]+\)", healed):
                        healed = re.sub(
                            r"(!\[[^\]]*\])\(/img/[^)]+\)",
                            lambda m: f"{m.group(1)}({shots[0]})",
                            healed,
                            count=1,
                        )
                    if position is not None and healed.startswith("---"):
                        healed = re.sub(
                            r"(?m)^sidebar_position:\s*\d+\s*$",
                            f"sidebar_position: {position}",
                            healed,
                            count=1,
                        )
                    if title and healed.startswith("---"):
                        expected_t = json.dumps(title, ensure_ascii=False)
                        healed = re.sub(r"(?m)^title:\s*.*$", f"title: {expected_t}", healed, count=1)
                        healed = re.sub(r"(?m)^sidebar_label:\s*.*$", f"sidebar_label: {expected_t}", healed, count=1)
                    if self._frontend_title_to_rel and "::" in key:
                        parts_k = key.split("::", 2)
                        if len(parts_k) == 3:
                            healed = _autolink_bold_portal_mentions(
                                healed, parts_k[2], self._frontend_title_to_rel, self._frontend_all_rel_paths
                            )
                    if healed != existing:
                        atomic_write_text(target, healed)
                except Exception:
                    pass
            self.manifest[key] = digest
            self.skipped_files.append(str(target))
            return
        up_to_date = (
            not self.force_rebuild
            and self.manifest.get(key) == digest
            and target.exists()
            and all(im.dest.exists() for im in all_imgs)
        )
        if up_to_date:
            try:
                existing = target.read_text(encoding="utf-8")
                healed = existing
                if position is not None:
                    healed = re.sub(r"(?m)^sidebar_position:\s*\d+\s*$", f"sidebar_position: {position}", healed, count=1)
                if title:
                    expected_t = json.dumps(title, ensure_ascii=False)
                    healed = re.sub(r"(?m)^title:\s*.*$", f"title: {expected_t}", healed, count=1)
                    healed = re.sub(r"(?m)^sidebar_label:\s*.*$", f"sidebar_label: {expected_t}", healed, count=1)
                if self._frontend_title_to_rel and "::" in key:
                    parts_k = key.split("::", 2)
                    if len(parts_k) == 3:
                        healed = _autolink_bold_portal_mentions(
                            healed, parts_k[2], self._frontend_title_to_rel, self._frontend_all_rel_paths
                        )
                if healed != existing:
                    atomic_write_text(target, healed)
            except Exception:
                pass
            self.skipped_files.append(str(target))
            return
        if self._limit_reached():
            return
        self._jobs.append(DocJob(
            label=label,
            key=key,
            target=target,
            payload=payload,
            compile_args={
                "doc_kind": doc_kind,
                "doc_id": doc_id,
                "title": title,
                "position": position,
                "section_mode": section_mode,
            },
            digest=digest,
            part=part,
            image=image,
            extra_images=list(extra_images or []),
        ))

    def _plan_document(
        self,
        *,
        key: str,
        target_dir: Path,
        slug: str,
        title: str,
        position: int,
        payload: dict[str, Any],
        doc_kind: str,
        label: str,
        image: ImageSpec | None = None,
        extra_images: list[ImageSpec] | None = None,
        max_list_items: dict[str, int] | None = None,
        max_parts: int | None = None,
        section_mode: str = "full",
        token_budget: int | None = None,
    ) -> int:
        """Split the payload if it is too big for the model, and queue one job per part."""
        chunks = split_payload(payload, token_budget or CHUNK_TOKEN_BUDGET, max_list_items=max_list_items)
        if max_parts is not None and max_parts >= 0 and len(chunks) > max_parts:
            chunks = chunks[:max_parts]
        total = len(chunks)
        if total == 0:
            return 0
        group = DocGroup(base_key=key, target_dir=target_dir, slug=slug, total=total)
        self._groups.append(group)

        for i, chunk in enumerate(chunks, start=1):
            part_slug = slug if i == 1 else f"{slug}-part-{i}"
            part_key = key if i == 1 else f"{key}::part-{i}"
            part_label = label if total == 1 else f"{label} [part {i}/{total}]"
            part_title = title if total == 1 else f"{title} (Part {i} of {total})"
            target = target_dir / f"{part_slug}.mdx"
            part_image = image if i == 1 else None
            group.keys.append(part_key)
            self._queue_single_job(
                key=part_key,
                target=target,
                doc_id=part_slug,
                title=part_title,
                position=position + i - 1,
                payload=chunk,
                doc_kind=doc_kind,
                label=part_label,
                section_mode=section_mode,
                part=(i, total) if total > 1 else None,
                image=part_image,
                extra_images=(extra_images if i == 1 else None),
            )
        return total

    # ------------------------------------------------------------------ running (concurrent)
    async def _run_job(self, job: DocJob) -> None:
        try:
            for im in ([job.image] if job.image else []) + list(job.extra_images or []):
                async with self._ocr_sem:
                    await asyncio.to_thread(_materialize_image, im)
            mdx = await self.compiler.compile_to_validated_mdx(
                payload=job.payload,
                with_frontmatter=self.with_frontmatter,
                image_path=job.image.dest if job.image else None,
                part=job.part,
                **job.compile_args,
            )
            if job.compile_args.get("doc_kind") == "technical":
                mdx = finalize_technical_mdx(
                    mdx, job.compile_args.get("title", ""), job.payload,
                    facts=self.tech_facts, reference_mdx=self._reference_mdx.get(job.key, ""),
                )
            elif job.compile_args.get("doc_kind") == "frontend" and self._frontend_title_to_rel and "::" in job.key:
                parts_k = job.key.split("::", 2)
                if len(parts_k) == 3:
                    mdx = _autolink_bold_portal_mentions(
                        mdx, parts_k[2], self._frontend_title_to_rel, self._frontend_all_rel_paths
                    )
            atomic_write_text(job.target, mdx)
            self.manifest[job.key] = job.digest        # recorded ONLY after a successful write
            self.save_manifest()
            self.generated_files.append(str(job.target))
            logger.info("Generated: %s", job.target)
        except (FatalLLMError, asyncio.CancelledError):
            raise
        except Exception as exc:
            self._record_failure(job.label, exc, job.key)

    async def run_jobs(self) -> None:
        jobs, self._jobs = self._jobs, []
        if not jobs:
            return
        logger.info("Generating %d file(s) with up to %d Gemini call(s) at a time.", len(jobs), self.compiler.concurrency)
        tasks: list[asyncio.Task[None]] = []

        async def guarded(job: DocJob) -> None:
            try:
                await self._run_job(job)
            except FatalLLMError as exc:
                self._fatal = self._fatal or exc
                for t in tasks:
                    if t is not asyncio.current_task():
                        t.cancel()

        tasks.extend(asyncio.create_task(guarded(j)) for j in jobs)
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._fatal:
            self.save_manifest()
            raise self._fatal

    # ------------------------------------------------------------------ after the run
    def _cleanup_stale_parts(self) -> None:
        """Delete `<slug>-part-N.mdx` files left over from an earlier, longer split of the same document."""
        for g in self._groups:
            if any(k in self.failed_keys for k in g.keys):
                continue
            for path in g.target_dir.glob(f"{g.slug}-part-*.mdx"):
                m = re.search(r"-part-(\d+)\.mdx$", path.name)
                part_key = f"{g.base_key}::part-{m.group(1)}" if m else ""
                if m and int(m.group(1)) > g.total and part_key in self.manifest:
                    path.unlink(missing_ok=True)
                    self.manifest.pop(part_key, None)
                    logger.info("Removed stale part: %s", path)
        self.save_manifest()

    def _write_failure_report(self) -> None:
        report = self.manifest_path.with_name("compile_failures.json")
        if self.failure_details:
            atomic_write_text(report, json.dumps(self.failure_details, indent=2, ensure_ascii=False) + "\n")
            logger.error("%d file(s) FAILED (details in %s). Run again to retry only these:", len(self.failure_details), report)
            for item in self.failure_details:
                logger.error("  - %s: %s", item["file"], item["reason"][:160])
        else:
            report.unlink(missing_ok=True)

    async def run(self, project_dir: Path, portal_filter: str | None = None) -> None:
        """Plan everything in order, generate concurrently, then clean up and report."""
        self.process_project_dir(project_dir, portal_filter)
        try:
            await self.run_jobs()
        finally:
            self._cleanup_stale_parts()
            self._write_failure_report()

    # ---------------------------------------------------------------- Frontend
    def process_frontend_folder(self, input_dir: Path, portal: str | None = None) -> None:
        portal = portal or DEFAULT_FRONTEND_PORTAL
        portal_structure = load_or_build_portal_structure(input_dir, compiler=self.compiler)
        nav_graph = build_site_graph_from_navigation(
            input_dir, portal_structure=portal_structure, portal=portal
        )
        if nav_graph is not None:
            planned_docs, route_map = nav_graph
            logger.info(
                "Portal '%s': %d page(s) planned via hybrid structure (%s, %d menu groups).",
                portal, len(planned_docs), portal_structure.get("source", "dom"), len(portal_structure.get("menus") or []),
            )
        else:
            files = find_json_files(input_dir)
            planned_docs, route_map = build_site_graph(files)
            logger.info("Portal '%s': %d unique page(s) after deduplication.", portal, len(planned_docs))

        portal_title = PORTAL_DISPLAY_NAMES.get(portal, f"{portal.title()} Documentation")
        portal_pos = PORTAL_SIDEBAR_POSITIONS.get(portal, 10)
        portal_root_dir, user_guide_dir, user_guide_label = self._portal_dirs(portal)

        write_docusaurus_category_json(portal_root_dir, portal_title, portal_pos, f"{portal_title} guides and workflows.")
        write_docusaurus_category_json(user_guide_dir, user_guide_label, 1, f"{portal_title} user guides.")

        if planned_docs:
            welcome_mdx = build_welcome_mdx(portal_title, planned_docs, root_slug=(portal == "admin"))
            atomic_write_text(user_guide_dir / "index.mdx", welcome_mdx)

        pii_terms = (
            collect_pii_terms([d.json_path for d in planned_docs], REDACT_TERMS, REDACT_PERSON_NAMES)
            if REDACT_SCREENSHOTS else []
        )

        self._frontend_title_to_rel = _build_title_to_rel_map(planned_docs)
        self._frontend_all_rel_paths = {d.rel_doc_path for d in planned_docs}
        active_frontend_keys: set[str] = set()
        cat_positions: dict[str, int] = {}
        sibling_counters: dict[str, int] = {}
        written_cats: set[str] = set()

        for doc in planned_docs:
            if self._limit_reached():
                break
            label = f"{portal}/{doc.rel_doc_path} ({doc.json_path.parent.name})"
            try:
                raw = load_and_check_json_file(doc.json_path)
                extracted = extract_structured_frontend_fields(raw)
                publisher = ScreenshotPublisher(self.static_root, portal, [doc.json_path.parent, input_dir])
                shot_ref: Any = str(doc.screenshot_path) if doc.screenshot_path else (
                    raw.get("screenshot") or raw.get("screenshotPath")
                )
                if isinstance(shot_ref, dict):
                    shot_ref = shot_ref.get("path") or shot_ref.get("file")
                resolved_shots = publisher.resolve_all(str(shot_ref) if shot_ref else None, doc.json_path.parent)
                web_paths = [wp for wp, _, _ in resolved_shots]
                shot_specs = [ImageSpec(src, dst, pii_terms) for _, src, dst in resolved_shots]

                links = []
                seen_targets: set[str] = set()
                link_sources: list[Any] = list(raw.get("links") or [])
                for extra_k in ("clickableElements", "buttons", "cards"):
                    if isinstance(raw.get(extra_k), list):
                        link_sources.extend(raw[extra_k])
                for sec in raw.get("sections") or []:
                    if isinstance(sec, dict) and isinstance(sec.get("links"), list):
                        link_sources.extend(sec["links"])
                for lnk in link_sources:
                    if not isinstance(lnk, dict):
                        continue
                    raw_href = lnk.get("href") or lnk.get("url") or lnk.get("to") or ""
                    if not raw_href or not isinstance(raw_href, str):
                        continue
                    href_route = normalize_route_path(raw_href)
                    if href_route in route_map and href_route != doc.route:
                        rel_target = compute_relative_doc_link(doc.rel_doc_path, route_map[href_route])
                        if rel_target not in seen_targets:
                            seen_targets.add(rel_target)
                            lbl = str(lnk.get("text") or lnk.get("label") or lnk.get("title") or lnk.get("ariaLabel") or href_route).strip()
                            if lbl:
                                links.append({"label": lbl[:80], "target": rel_target})

                # Also add verified internal links for any portal pages explicitly mentioned in this page's text
                if not doc.is_dropdown_only and not doc.is_modal_overlay:
                    page_text_low = " ".join(
                        extracted.get("headings", [])
                        + [extracted.get("summary_text", "")]
                        + [
                            " ".join(s.get("paragraphs", []) + s.get("list_items", []))
                            for s in extracted.get("sections", [])
                            if isinstance(s, dict)
                        ]
                    ).lower()
                    for t_key, t_rel in self._frontend_title_to_rel.items():
                        if t_rel == doc.rel_doc_path or len(t_key) < 4:
                            continue
                        if t_key in page_text_low or any(
                            alias in page_text_low for alias, canon in _PORTAL_LINK_ALIASES.items() if canon == t_key
                        ):
                            rel_target = compute_relative_doc_link(doc.rel_doc_path, t_rel)
                            if rel_target not in seen_targets:
                                seen_targets.add(rel_target)
                                links.append({"label": t_key.title()[:80], "target": rel_target})

                if doc.is_dropdown_only:
                    # Isolate dropdown-only captures from the unrelated background page behind the menu
                    page = FrontendPageItem(
                        route=doc.route,
                        title=doc.title,
                        category_slug=doc.category_slug or "general",
                        category_label=doc.category_label or "General",
                        headings=[doc.title],
                        summary_text="",
                        sections=[],
                        form_fields=[],
                        buttons=extracted["buttons"][:25],
                        table_headers=[],
                        screenshots=web_paths,
                        links=links,
                        raw_content={"dropdown_menu_only": True},
                    )
                elif doc.is_modal_overlay:
                    # Deterministically strip dimmed background DOM behind open modal/dialog overlays
                    page = FrontendPageItem(
                        route=doc.route,
                        title=doc.title,
                        category_slug=doc.category_slug or "general",
                        category_label=doc.category_label or "General",
                        headings=[doc.title],
                        summary_text="",
                        sections=[],
                        form_fields=[],
                        buttons=[],
                        table_headers=[],
                        screenshots=web_paths,
                        links=links,
                        raw_content={"modal_overlay_only": True},
                    )
                else:
                    page = FrontendPageItem(
                        route=doc.route,
                        title=doc.title,
                        category_slug=doc.category_slug or "home",
                        category_label=doc.category_label or "Home",
                        breadcrumbs=extracted.get("breadcrumbs", []),
                        headings=extracted["headings"],
                        summary_text=extracted["summary_text"],
                        sections=extracted.get("sections", []),
                        form_fields=extracted["form_fields"],
                        buttons=extracted["buttons"],
                        table_headers=extracted.get("table_headers", []),
                        screenshots=web_paths,
                        links=links,
                    )

                if doc.category_trail:
                    for rel_dir, lbl, explicit_pos in doc.category_trail:
                        if rel_dir in written_cats:
                            continue
                        parent_key = Path(rel_dir).parent.as_posix()
                        if parent_key == ".":
                            order = explicit_pos
                        elif explicit_pos != 50:
                            order = explicit_pos
                            sibling_counters[parent_key] = max(sibling_counters.get(parent_key, 0), explicit_pos)
                        else:
                            sibling_counters[parent_key] = sibling_counters.get(parent_key, 0) + 1
                            order = sibling_counters[parent_key]
                        write_docusaurus_category_json(user_guide_dir / rel_dir, lbl, order, f"{lbl} guides.")
                        written_cats.add(rel_dir)
                else:
                    if doc.parent_category_slug and doc.parent_category_slug not in written_cats:
                        p_dir = user_guide_dir / doc.parent_category_slug
                        p_order = (
                            doc.section_position
                            if doc.section_position != 50
                            else CATEGORY_ORDER.get(doc.parent_category_slug, (doc.parent_category_label, 50))[1]
                        )
                        write_docusaurus_category_json(p_dir, doc.parent_category_label, p_order, f"{doc.parent_category_label} guides.")
                        written_cats.add(doc.parent_category_slug)

                    if doc.category_slug and doc.category_slug not in written_cats:
                        if doc.parent_category_slug:
                            sibling_counters[doc.parent_category_slug] = sibling_counters.get(doc.parent_category_slug, 0) + 1
                            order = sibling_counters[doc.parent_category_slug]
                        elif doc.section_position != 50:
                            order = doc.section_position
                        else:
                            order = CATEGORY_ORDER.get(doc.category_slug, (doc.category_label, 50))[1]
                        write_docusaurus_category_json(user_guide_dir / doc.category_slug, doc.category_label, order, f"{doc.category_label} guides.")
                        written_cats.add(doc.category_slug)

                cat_dir = (user_guide_dir / doc.category_slug) if doc.category_slug else user_guide_dir

                # Keep standalone files and subfolders in the same directory on one non-overlapping position scale
                sibling_counters[doc.category_slug] = max(
                    sibling_counters.get(doc.category_slug, 0) + 1,
                    doc.position if doc.position > 0 else 0,
                )
                start = sibling_counters[doc.category_slug]
                doc_key = f"frontend::{portal}::{doc.rel_doc_path}"
                active_frontend_keys.add(doc_key)
                used = self._plan_document(
                    key=doc_key,
                    target_dir=cat_dir,
                    slug=doc.doc_slug,
                    title=doc.title,
                    position=start,
                    payload=page.model_dump(),
                    doc_kind="frontend",
                    label=label,
                    image=shot_specs[0] if shot_specs else None,
                    extra_images=shot_specs[1:] if len(shot_specs) > 1 else None,
                )
                sibling_counters[doc.category_slug] = start + used - 1
                cat_positions[doc.category_slug] = start + used - 1
            except FatalLLMError:
                raise
            except Exception as exc:
                self._record_failure(label, exc)

        # Prune stale manifest keys & orphan .mdx files for THIS portal only (never on --limit runs or fatal errors)
        if self.limit == 0 and not self._fatal and active_frontend_keys:
            prefix = f"frontend::{portal}::"
            stale_keys = [
                k for k in list(self.manifest.keys())
                if k.startswith(prefix) and k not in active_frontend_keys
                and not any(k.startswith(f"{ak}::part-") for ak in active_frontend_keys)
            ]
            for sk in stale_keys:
                self.manifest.pop(sk, None)
                rel_mdx = sk[len(prefix):].split("::part-", 1)[0]
                if rel_mdx and rel_mdx != "index.mdx":
                    orphan = user_guide_dir / rel_mdx
                    if orphan.is_file():
                        try:
                            orphan.unlink()
                            logger.info("Removed orphan doc: %s", orphan)
                            parent = orphan.parent
                            while parent != user_guide_dir and parent.is_dir():
                                remaining = [p for p in parent.iterdir() if p.name != "_category_.json"]
                                if remaining:
                                    break
                                cat_j = parent / "_category_.json"
                                if cat_j.is_file():
                                    cat_j.unlink()
                                parent.rmdir()
                                parent = parent.parent
                        except OSError:
                            pass
            if stale_keys:
                logger.info("Pruned %d stale manifest entr(y/ies) for portal '%s'.", len(stale_keys), portal)
                self.save_manifest()

    # ---------------------------------------------------------------- Backend Technical (Subset of Admin)
    def _process_technical_v2_suite(self, technical_root: Path, tech_out_root: Path, repo_json_path: Path) -> None:
        """Process the 4-file v2 technical analysis suite + cross-cutting subsystem overviews."""
        repo_raw = load_and_check_json_file(repo_json_path)
        if not isinstance(repo_raw, dict):
            raise ValueError(f"{repo_json_path} must contain a JSON object.")

        modules_path = technical_root / "modules-analysis.json"
        cx_path = technical_root / "client-extensions-analysis.json"
        frag_path = technical_root / "fragments-analysis.json"

        section_links: list[tuple[str, str, str]] = [
            ("Architecture Overview", "Purpose, scope, system building blocks, runtime view, and how requests and data flow.", "./architecture-overview.mdx"),
        ]
        for cat, title, desc, _ in _V2_SUBSYSTEM_SPECS:
            section_links.append((title, desc, f"./{slugify(title)}.mdx"))
        if modules_path.is_file():
            _l = _label_from_file(modules_path)
            section_links.append((_l, f"What each unit in {_l} does, when it runs, and what it depends on.", "./modules/index.mdx"))
        if cx_path.is_file():
            _l = _label_from_file(cx_path)
            section_links.append((_l, f"What each unit in {_l} does, when it runs, and what it depends on.", "./client-extensions/index.mdx"))
        if frag_path.is_file():
            _l = _label_from_file(frag_path)
            section_links.append((_l, f"What the fragments in {_l} do, when they render, and what they depend on.", "./fragments/index.mdx"))

        # 1. Deterministic 0-LLM Summary Page (technical/index.mdx)
        summary_mdx = _build_technical_summary_mdx(repo_raw, section_links, repo_json_path.name)
        atomic_write_text(tech_out_root / "index.mdx", summary_mdx)
        logger.info("Generated deterministic technical summary: %s", tech_out_root / "index.mdx")

        # 2. Architecture Overview (from repository-analysis.json)
        repo_compact = compact_repository_analysis_v2(repo_raw)
        # verified links the model may use inline (relative to the technical folder root)
        repo_compact["links"] = [{"label": t, "target": l} for t, _d, l in section_links]
        repo_compact["sectionGuide"] = [{"section": t, "covers": d, "target": l} for t, d, l in section_links]
        # Load & compact modules + client-extensions once so subsystem overviews can reference them
        mod_raw_keep: dict[str, Any] | None = None
        cx_raw_keep: dict[str, Any] | None = None
        frag_raw_keep: dict[str, Any] | None = None
        mod_overview: dict[str, Any] | None = None
        mod_registry: list[tuple[str, str]] = []
        mod_items: list[dict[str, Any]] = []
        if modules_path.is_file():
            mod_raw = load_and_check_json_file(modules_path)
            if isinstance(mod_raw, dict):
                mod_overview, mod_items = extract_modules_analysis_v2(mod_raw)
                mod_registry = [
                    (str(m.get("moduleName") or ""), str(m.get("modulePath") or ""))
                    for m in (mod_raw.get("modules") or []) if isinstance(m, dict)
                ]
            mod_raw_keep = mod_raw if isinstance(mod_raw, dict) else None
            del mod_raw

        cx_overview: dict[str, Any] | None = None
        cx_items: list[dict[str, Any]] = []
        if cx_path.is_file():
            cx_raw = load_and_check_json_file(cx_path)
            if isinstance(cx_raw, dict):
                cx_overview, cx_items = extract_client_extensions_v2(cx_raw, section_root="client-extensions")
            cx_raw_keep = cx_raw if isinstance(cx_raw, dict) else None
            del cx_raw

        frag_overview: dict[str, Any] | None = None
        frag_items: list[dict[str, Any]] = []
        if frag_path.is_file():
            frag_raw = load_and_check_json_file(frag_path)
            if isinstance(frag_raw, dict):
                frag_overview, frag_items = extract_fragments_v2(frag_raw, section_root=(tech_out_root / "fragments").name)
            frag_raw_keep = frag_raw if isinstance(frag_raw, dict) else None
            del frag_raw

        # Facts extracted in code (objects, DTOs, config classes, REST apps, entry points, Dockerfiles, relation
        # evidence). Platform-specific rules come from the profile (TECH_PROFILE), the rest is generic.
        facts = build_facts(mod_raw_keep, cx_raw_keep, load_profile(), repo_raw, frag_raw_keep)
        add_module_dependencies(facts, mod_items)
        self.tech_facts = facts
        self.tech_out_root = tech_out_root
        del mod_raw_keep, cx_raw_keep, frag_raw_keep
        logger.info("Technical facts: %d modules, %d objects, %d DTOs, %d config classes, %d REST apps, %d entry points, profile=%s",
                    len(facts["modules"]), len(facts["objects"]), len(facts["dtos"]), len(facts["configClasses"]),
                    len(facts["restApps"]), len(facts["lifecycle"]), facts.get("profile") or "none")

        self.tech_expected = {
            "modules": [m["name"] for m in facts["modules"]],
            "client extensions": [str(c.get("title") or c.get("extensionName") or "") for c in cx_items],
            "fragments": sorted({str(f.get("title") or f.get("name") or "") for f in frag_items}),
            "platform objects": [o["name"] for o in facts["objects"]],
            "OSGi configuration classes": [c["class"] for c in facts["configClasses"]],
            "JAX-RS applications": [a["app"] for a in facts["restApps"]],
            "entry-point classes": [x["class"] for x in facts["lifecycle"]],
            "DTO classes": [d["dto"] for d in facts["dtos"]],
        }

        # 2b. Architecture Overview: the model gets the verified relations (the only arrows it may draw) and the
        # entry-point table is appended as generated content
        repo_compact["verifiedFacts"] = compact_facts_for_model("architecture", facts)
        arch_ref = render_reference("architecture", facts)
        repo_compact["verifiedFacts"]["tablesVersion"] = hashlib.md5(arch_ref.encode("utf-8")).hexdigest()[:8]
        self._reference_mdx["technical::v2::architecture-overview"] = arch_ref
        self._plan_document(
            key="technical::v2::architecture-overview",
            target_dir=tech_out_root,
            slug="architecture-overview",
            title="Architecture Overview",
            position=2,
            payload=repo_compact,
            doc_kind="technical",
            label="technical/repository-analysis.json",
            token_budget=90_000,
        )


        # Relationship graph between module / client-extension / fragment pages (adds `connections` + `links` to each
        # payload, used by the model for inline links and by finalize_technical_mdx for the connections section).
        annotate_connections(
            mod_items=mod_items, cx_items=cx_items,
            frag_specs=frag_items if (frag_overview or {}).get("layout") == "hierarchy" else [],
            registry=mod_registry,
            base_uris={b["baseURI"]: b["module"] for b in facts["baseUris"]},
            ce_served=facts.get("ceServedBy") or {},
        )

        # Now that the fragments overview exists, rebuild the summary so it can show the real fragment count.
        if frag_overview:
            atomic_write_text(tech_out_root / "index.mdx",
                              _build_technical_summary_mdx(repo_raw, section_links, repo_json_path.name, frag_overview))

        # The inventory is part of the docs. A separate README copy is optional (TECH_WRITE_README=1).
        if TECH_WRITE_README:
            readme_dir = (self.project_dir or self.docs_root.parent.parent) / "generated"
            atomic_write_text(readme_dir / "README.md", _build_inventory_readme(repo_raw, mod_overview, cx_overview, frag_overview))
            logger.info("Generated workspace inventory README: %s", readme_dir / "README.md")
        del repo_raw

        # 3. Cross-Cutting Subsystem Overviews (Data, Authentication, Integrations, Infrastructure)
        for pos, (cat, title, _desc, keywords) in enumerate(_V2_SUBSYSTEM_SPECS, start=3):
            if self._limit_reached():
                return
            sub_payload = _build_v2_subsystem_slice(cat, title, keywords, repo_compact, mod_overview, cx_overview, facts)
            ref_md = render_reference(cat, facts)
            if ref_md and isinstance(sub_payload.get("verifiedFacts"), dict):
                sub_payload["verifiedFacts"]["tablesVersion"] = hashlib.md5(ref_md.encode("utf-8")).hexdigest()[:8]
            self._reference_mdx[f"technical::v2::subsystem::{cat}"] = ref_md
            slug = slugify(title)
            self._plan_document(
                key=f"technical::v2::subsystem::{cat}",
                target_dir=tech_out_root,
                slug=slug,
                title=title,
                position=pos,
                payload=sub_payload,
                doc_kind="technical",
                label=f"technical/v2/{cat}",
                token_budget=90_000,
            )

        # 3b. Data Dictionary: every DTO with its fields, generated without the model
        dict_mdx = render_dictionary_page(facts)
        if dict_mdx:
            atomic_write_text(tech_out_root / f"{DICTIONARY_SLUG}.mdx", dict_mdx)
            logger.info("Generated deterministic data dictionary: %s (%d DTOs)", tech_out_root / f"{DICTIONARY_SLUG}.mdx", len(facts["dtos"]))

        # 4. Modules (deterministic directory + 1 unified page per module)
        if mod_overview and not self._limit_reached():
            mod_dir = tech_out_root / "modules"
            write_docusaurus_category_json(
                mod_dir, mod_overview["title"], 7,
                f"What each item in {mod_overview['title']} does, when it runs, and what it depends on.",
                use_index_doc=True,
            )
            atomic_write_text(mod_dir / "index.mdx",
                              _build_modules_index_mdx(mod_overview).rstrip() + "\n\n" + render_modules_reference(facts))
            logger.info("Generated deterministic modules directory: %s (%d modules)", mod_dir / "index.mdx", len(mod_items))
            self._plan_tree_items(mod_dir, mod_items, "technical::v2::modules",
                                  "technical/modules-analysis.json", mod_overview["title"])

        # 5. Client Extensions (deterministic directory + 1 unified page per extension)
        if cx_overview and not self._limit_reached():
            cx_dir = tech_out_root / "client-extensions"
            write_docusaurus_category_json(
                cx_dir, cx_overview["title"], 8,
                f"What each item in {cx_overview['title']} does, when it runs, and what it depends on.",
                use_index_doc=True,
            )
            atomic_write_text(cx_dir / "index.mdx", _build_client_extensions_index_mdx(cx_overview))
            logger.info("Generated deterministic Client Extensions directory: %s (%d extensions)", cx_dir / "index.mdx", len(cx_items))
            self._plan_tree_items(cx_dir, cx_items, "technical::v2::client-extensions",
                                  "technical/client-extensions-analysis.json", cx_overview["title"])

        # 6. Fragments (deterministic directory + 1 unified page per group)
        if frag_overview is not None and not self._limit_reached():
            frag_dir = tech_out_root / "fragments"
            write_docusaurus_category_json(
                frag_dir, frag_overview["title"], 9,
                f"Where to read about each group in {frag_overview['title']}.",
                use_index_doc=True,
            )
            atomic_write_text(frag_dir / "index.mdx", _build_fragments_index_mdx(frag_overview))
            logger.info("Generated deterministic Fragments directory: %s (%d groups, %d fragments)",
                        frag_dir / "index.mdx", len(frag_overview.get("collections") or []),
                        sum(len(c.get("fragments") or []) for c in frag_overview.get("collections") or []))
            if frag_overview.get("layout") == "hierarchy":
                self._plan_fragment_hierarchy(frag_dir, frag_items)
            else:
                self._plan_fragment_tree(frag_dir, frag_overview, frag_items)

    def write_coverage_report(self) -> int:
        """Write generated/coverage-report.md and return how many expected items are missing from the pages."""
        from .coverage import build_coverage_report

        if not self.tech_out_root or not self.tech_expected:
            return 0
        report, missing = build_coverage_report(self.tech_expected, self.tech_out_root)
        out_dir = (self.project_dir or self.docs_root.parent.parent) / "generated"
        atomic_write_text(out_dir / "coverage-report.md", report)
        logger.info("Coverage report: %s (%d expected item(s) not found on any page)", out_dir / "coverage-report.md", missing)
        return missing

    def _plan_tree_items(
        self, section_dir: Path, items: list[dict[str, Any]], key_prefix: str, label_prefix: str, section_title: str,
    ) -> None:
        """Queue one page per item, nested in the folders given by item['relDir'] (from the file path)."""
        counters: dict[tuple[str, ...], int] = defaultdict(lambda: 1)   # next sidebar position per folder
        folders = sorted({tuple(it["relDir"][:n]) for it in items for n in range(1, len(it["relDir"]) + 1)})
        for d in folders:
            counters[d[:-1]] += 1
            write_docusaurus_category_json(
                section_dir.joinpath(*d), _dir_label(d[-1]), counters[d[:-1]],
                f"{section_title}: {_dir_label(d[-1])}.",
            )
        for item in items:
            if self._limit_reached():
                return
            d = tuple(item["relDir"])
            counters[d] += 1
            payload = {k: v for k, v in item.items() if k not in ("relDir", "path")}
            self._plan_document(
                key=f"{key_prefix}::{item['path']}",
                target_dir=section_dir.joinpath(*d),
                slug=item["slug"],
                title=item["title"],
                position=counters[d],
                payload=payload,
                doc_kind="technical",
                label=f"{label_prefix} ({item['title']})",
                token_budget=90_000,
            )

    def _plan_fragment_hierarchy(self, frag_dir: Path, specs: list[dict[str, Any]]) -> None:
        """Mirror the analyzer's folder tree: a folder + directory page per group, one page per leaf."""
        for spec in specs:
            target = frag_dir.joinpath(*spec["relDir"])
            kind = spec["kind"]
            if kind == "directory":
                write_docusaurus_category_json(
                    target, spec["title"], spec["position"], f"Items in {spec['title']}.", use_index_doc=True,
                )
                atomic_write_text(target / "index.mdx", _build_fragment_dir_index_mdx(spec))
            elif kind == "static":
                atomic_write_text(target / f"{spec['slug']}.mdx", _build_static_fragment_mdx(spec))
            else:
                if self._limit_reached():
                    continue
                self._plan_document(
                    key=f"technical::v2::fragments::{'/'.join(spec['relDir'] + [spec['slug']])}",
                    target_dir=target,
                    slug=spec["slug"],
                    title=spec["title"],
                    position=spec["position"],
                    payload=spec["payload"],
                    doc_kind="technical",
                    label=f"technical/fragments-analysis.json ({'/'.join(spec['relDir'] + [spec['slug']])})",
                    token_budget=90_000,
                )

    def _plan_fragment_tree(self, frag_dir: Path, frag_overview: dict[str, Any], page_specs: list[dict[str, Any]]) -> None:
        """One folder per collection; index.mdx per collection; pages only where the size calls for them."""
        by_col: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for spec in page_specs:
            by_col[spec["relDir"][0]].append(spec)
        for idx, col in enumerate(frag_overview.get("collections") or [], start=2):
            col_dir = frag_dir / col["slug"]
            write_docusaurus_category_json(
                col_dir, col["collection"], idx,
                f"Fragments in the {col['collection']} collection.", use_index_doc=True,
            )
            if col["layout"] == "split":
                atomic_write_text(col_dir / "index.mdx", _build_fragment_collection_index_mdx(col))
            position = 1
            for spec in by_col.get(col["slug"], []):
                if self._limit_reached():
                    return
                position += 1 if spec["slug"] != "index" else 0
                self._plan_document(
                    key=f"technical::v2::fragments::{col['slug']}/{spec['slug']}",
                    target_dir=col_dir,
                    slug=spec["slug"],
                    title=spec["title"],
                    position=position,
                    payload=spec["payload"],
                    doc_kind="technical",
                    label=f"technical/fragments-analysis.json ({col['collection']} / {spec['title']})",
                    token_budget=90_000,
                )

    def process_technical_dir(self, technical_root: Path) -> None:
        dev_docs_dir = self._ensure_admin_developer_docs_dir()
        tech_out_root = dev_docs_dir / "technical"
        write_docusaurus_category_json(
            tech_out_root,
            "Technical Documentation",
            2,
            "Architecture, data, authentication, infrastructure, and per-module documentation.",
            use_index_doc=True,
        )

        repo_v2 = technical_root / "repository-analysis.json"
        if repo_v2.is_file():
            logger.info("Detected v2 4-file technical analysis suite (%s).", repo_v2.name)
            self._process_technical_v2_suite(technical_root, tech_out_root, repo_v2)
            return

        items_by_cat: dict[str, list[tuple[TechnicalDocItem, str]]] = {cat: [] for cat in TECHNICAL_CATEGORIES}

        top_level_jsons = sorted(
            (p for p in technical_root.glob("*.json") if p.is_file() and not _is_ignored_json(p)),
            key=_natural_sort_key,
        )
        if top_level_jsons:
            compacted_parts: list[dict[str, Any]] = []
            for jf in top_level_jsons:
                try:
                    raw = load_and_check_json_file(jf)
                    if isinstance(raw, dict):
                        compacted_parts.append(compact_technical_json(raw, "architecture", jf.stem))
                    del raw
                except FatalLLMError:
                    raise
                except Exception as exc:
                    self._record_failure(f"technical/{jf.name}", exc)

            if compacted_parts:
                merged_compact = _merge_compacted_technical_parts(compacted_parts)
                src_names = ", ".join(p.name for p in top_level_jsons)
                for cat in TECHNICAL_CATEGORIES:
                    sliced = _slice_technical_for_category(merged_compact, cat)
                    if not sliced:
                        continue
                    label = f"technical/{cat}/combined ({src_names})"
                    try:
                        items_by_cat[cat].append((TechnicalDocItem.model_validate(sliced), label))
                    except Exception as exc:
                        self._record_failure(label, exc)

        for cat in TECHNICAL_CATEGORIES:
            cat_src = technical_root / cat
            if not cat_src.is_dir():
                continue
            try:
                files = find_json_files(cat_src)
            except FileNotFoundError:
                continue
            for jf in files:
                label = f"technical/{cat}/{jf.name}"
                try:
                    raw = load_and_check_json_file(jf)
                    compacted = compact_technical_json(raw, cat, jf.stem)
                    del raw
                    items_by_cat[cat].append((TechnicalDocItem.model_validate(compacted), label))
                except FatalLLMError:
                    raise
                except Exception as exc:
                    self._record_failure(label, exc)

        # Flat file directly under technical/ if 1 total MDX; subfolder ONLY if 2+ MDX files
        for idx, cat in enumerate(TECHNICAL_CATEGORIES, start=1):
            entries = items_by_cat.get(cat) or []
            if not entries:
                continue

            total_files = sum(
                len(split_payload(item.model_dump(), CHUNK_TOKEN_BUDGET))
                for item, _ in entries
            )
            cat_label, cat_desc, _ = TECHNICAL_CATEGORY_META.get(
                cat, (cat.title(), f"{cat.title()} documentation.", ())
            )

            if total_files == 1:
                target_dir = tech_out_root
                start_pos = idx
            else:
                target_dir = tech_out_root / cat
                write_docusaurus_category_json(target_dir, cat_label, idx, cat_desc)
                start_pos = 1

            pos = start_pos
            for item, label in entries:
                if self._limit_reached():
                    return
                slug = slugify(item.title)
                pos += self._plan_document(
                    key=f"technical::{cat}::{slug}",
                    target_dir=target_dir,
                    slug=slug,
                    title=item.title,
                    position=pos,
                    payload=item.model_dump(),
                    doc_kind="technical",
                    label=label,
                )

    # ---------------------------------------------------------------- Backend API (Subset of Admin)
    def process_backend_api_json(
        self,
        json_path: Path,
        api_source: str,
        portal: str | None = None,
        *,
        api_group_slug: str = "admin-api",
        api_group_label: str = "Admin API",
        api_group_pos: int = 1,
    ) -> None:
        if api_source == "liferay-api" and MAX_LIFERAY_API_FILES and self._liferay_api_planned[api_group_slug] >= MAX_LIFERAY_API_FILES:
            logger.info(
                "Skipping %s (%s): already reached MAX_LIFERAY_API_FILES (%d).",
                json_path.name, api_group_slug, MAX_LIFERAY_API_FILES,
            )
            return

        raw = load_and_check_json_file(json_path)
        if not isinstance(raw, dict):
            raise ValueError(f"{json_path} must contain a JSON object.")
        raw.setdefault("portal", portal or DEFAULT_API_PORTAL)
        raw.setdefault("api_source", api_source)
        bundle = BackendApiBundle.model_validate(raw)

        dev_docs_dir = self._ensure_admin_developer_docs_dir()
        apis_dir = dev_docs_dir / "apis"
        write_docusaurus_category_json(apis_dir, "APIs and Services", 1, "Admin and Client REST API specifications.")

        group_dir = apis_dir / api_group_slug
        write_docusaurus_category_json(
            group_dir,
            api_group_label,
            api_group_pos,
            f"{api_group_label} specifications.",
        )

        api_source_label = "Liferay API" if bundle.api_source == "liferay-api" else "Spring Boot API"
        sub_dir = group_dir / bundle.api_source
        write_docusaurus_category_json(
            sub_dir,
            api_source_label,
            1 if bundle.api_source == "liferay-api" else 2,
            f"{api_group_label} — {api_source_label} reference.",
            use_index_doc=True,  # binds index.mdx directly to the category click
        )

        grouped: dict[str, list[Any]] = {}
        spec_method_counts: Counter[str] = Counter()
        for ep in bundle.endpoints:
            grouped.setdefault(ep.controller_or_tag.strip() or "General", []).append(ep)
            spec_method_counts[ep.method.upper()] += 1

        doc_kind = "liferay_api" if bundle.api_source == "liferay-api" else "springboot_api"
        generated_groups: list[dict[str, Any]] = []
        group_position = 1

        for tag, endpoints in grouped.items():
            if self._limit_reached():
                break

            is_liferay = bundle.api_source == "liferay-api"
            if is_liferay and MAX_LIFERAY_API_FILES and self._liferay_api_planned[api_group_slug] >= MAX_LIFERAY_API_FILES:
                logger.info(
                    "Reached MAX_LIFERAY_API_FILES (%d) in %s; stopping Liferay API generation and continuing with the rest of the pipeline.",
                    MAX_LIFERAY_API_FILES, json_path.name,
                )
                break

            slug = slugify(tag)
            overview_slug = f"{slug}-overview"
            api_group_dir = sub_dir / slug
            write_docusaurus_category_json(api_group_dir, tag, group_position, f"{tag} overview and endpoints.")
            group_position += 1

            # Group endpoints by HTTP method in canonical order (GET, POST, PUT, PATCH, DELETE, ...)
            by_method: dict[str, list[Any]] = {}
            for ep in endpoints:
                by_method.setdefault(ep.method.upper(), []).append(ep)
            ordered_methods = [m for m in HTTP_METHOD_ORDER if m in by_method] + [
                m for m in sorted(by_method) if m not in HTTP_METHOD_ORDER
            ]

            # Reserve 1 slot for `<api-slug>-overview.mdx` (LLM), then allocate remaining slots to individual endpoints
            if is_liferay and MAX_LIFERAY_API_FILES:
                self._liferay_api_planned[api_group_slug] += 1

            endpoints_dir = api_group_dir / "endpoints"
            documented_methods: list[str] = []
            documented_method_counts: Counter[str] = Counter()
            documented_total = 0

            method_pos = 1
            for method in ordered_methods:
                if self._limit_reached():
                    break
                if is_liferay and MAX_LIFERAY_API_FILES and self._liferay_api_planned[api_group_slug] >= MAX_LIFERAY_API_FILES:
                    break

                method_eps = by_method[method]
                # Cap endpoints queued for this method if MAX_LIFERAY_API_FILES is active
                if is_liferay and MAX_LIFERAY_API_FILES:
                    budget_left = MAX_LIFERAY_API_FILES - self._liferay_api_planned[api_group_slug]
                    if budget_left <= 0:
                        break
                    planned_eps = method_eps[:budget_left]
                else:
                    planned_eps = method_eps

                if not planned_eps:
                    continue

                if not documented_methods:
                    write_docusaurus_category_json(endpoints_dir, "Endpoints", 2, f"{tag} REST endpoints by HTTP method.")

                method_lower = method.lower()
                method_dir = endpoints_dir / method_lower
                write_docusaurus_category_json(method_dir, method, method_pos, f"{tag} {method} endpoints.")
                method_pos += 1
                documented_methods.append(method)

                seen_slugs: set[str] = {f"{method_lower}-overview"}
                method_overview_entries: list[dict[str, str]] = []

                for ep_idx, ep in enumerate(planned_eps, start=2):
                    ep_slug = _safe_endpoint_slug(method, ep.path, seen_slugs)
                    ep_title = f"{method} {ep.path}"
                    ep_payload = {
                        "service_name": bundle.service_name,
                        "base_path": bundle.base_path,
                        "api_group": tag,
                        "method_overview_link": f"./{method_lower}-overview.mdx",
                        "api_overview_link": f"../../{overview_slug}.mdx",
                        "endpoints": [ep.model_dump()],
                    }
                    self._queue_single_job(
                        key=f"api::{api_group_slug}::{bundle.api_source}::{slug}::{method_lower}::{ep_slug}",
                        target=method_dir / f"{ep_slug}.mdx",
                        doc_id=ep_slug,
                        title=ep_title,
                        position=ep_idx,
                        payload=ep_payload,
                        doc_kind=doc_kind,
                        label=f"api/{api_group_slug}/{bundle.api_source}/{tag}/{method}/{ep_slug} ({json_path.name})",
                        section_mode="endpoints",
                    )
                    method_overview_entries.append({
                        "path": ep.path,
                        "summary": ep.summary or ep.description or "",
                        "slug": ep_slug,
                    })
                    documented_method_counts[method] += 1
                    documented_total += 1
                    if is_liferay:
                        self._liferay_api_planned[api_group_slug] += 1

                # Deterministic (0 LLM calls) `<method>-overview.mdx` with exact counts + clickable links
                method_overview_mdx = _build_method_overview_mdx(
                    api_tag=tag,
                    api_slug=slug,
                    overview_slug=overview_slug,
                    method=method,
                    total_method_endpoints=len(method_eps),
                    endpoint_entries=method_overview_entries,
                )
                atomic_write_text(method_dir / f"{method_lower}-overview.mdx", method_overview_mdx)

            # Queue `<api-slug>-overview.mdx` linking ONLY to methods actually generated (zero broken links)
            overview_payload = _build_api_overview_payload(bundle, tag, endpoints, documented_methods)
            self._queue_single_job(
                key=f"api::{api_group_slug}::{bundle.api_source}::{slug}::overview",
                target=api_group_dir / f"{overview_slug}.mdx",
                doc_id=overview_slug,
                title=f"{tag} Overview",
                position=1,
                payload=overview_payload,
                doc_kind=doc_kind,
                label=f"api/{api_group_slug}/{bundle.api_source}/{tag} Overview ({json_path.name})",
                section_mode="overview",
            )

            generated_groups.append({
                "tag": tag,
                "slug": slug,
                "overview_slug": overview_slug,
                "total_endpoints": len(endpoints),
                "documented_endpoints": documented_total,
                "methods": documented_method_counts,
            })

        # Deterministic (0 LLM calls) landing page: `liferay-api/index.mdx` or `springboot-api/index.mdx`
        source_index_mdx = _build_api_source_index_mdx(
            api_source_label=api_source_label,
            service_name=bundle.service_name,
            base_path=bundle.base_path,
            total_groups_in_spec=len(grouped),
            total_endpoints_in_spec=len(bundle.endpoints),
            spec_method_counts=spec_method_counts,
            generated_groups=generated_groups,
        )
        atomic_write_text(sub_dir / "index.mdx", source_index_mdx)

    # ---------------------------------------------------------------- Full Project
    def process_project_dir(self, project_dir: Path, portal_filter: str | None = None) -> None:
        self.project_dir = project_dir
        frontend_root = project_dir / "frontend"
        if frontend_root.is_dir():
            for pdir in sorted((p for p in frontend_root.iterdir() if p.is_dir()), key=_natural_sort_key):
                pname = pdir.name.lower()
                if portal_filter and pname != portal_filter:
                    continue
                if pname in ALLOWED_PORTALS:
                    try:
                        self.process_frontend_folder(pdir, portal=pname)
                    except FileNotFoundError:
                        logger.warning("No JSONs in %s", pdir)

        # Backend APIs & Technical docs belong under admin-documentation/developer-docs/
        if not portal_filter or portal_filter == "admin":
            # Support hyphenated, spaced, or underscored folder names (`admin-api` / `admin api` / `admin_api`,
            # `client-api` / `client api` / `client_api`) plus legacy `backend/api/` fallback.
            backend_root = project_dir / "backend"

            def _pick_dir(parent: Path, *candidates: str) -> Path:
                for name in candidates:
                    cand = parent / name
                    if cand.is_dir():
                        return cand
                return parent / candidates[0]

            admin_api_base = _pick_dir(backend_root, "admin-api", "admin api", "admin_api", "api")
            client_api_base = _pick_dir(backend_root, "client-api", "client api", "client_api")
            api_scan_plan: list[tuple[str, str, int, str, Path]] = [
                ("admin-api", "Admin API", 1, "liferay-api", _pick_dir(admin_api_base, "liferay", "liferay-api", "liferay api")),
                ("admin-api", "Admin API", 1, "springboot-api", _pick_dir(admin_api_base, "springboot", "spring-boot", "springboot-api", "spring boot")),
                ("client-api", "Client API", 2, "liferay-api", client_api_base),
            ]
            for group_slug, group_label, group_pos, api_source, api_dir in api_scan_plan:
                if api_dir.is_dir():
                    for jf in sorted((p for p in api_dir.rglob("*.json") if not _is_ignored_json(p)), key=_natural_sort_key):
                        if self._limit_reached():
                            return
                        try:
                            self.process_backend_api_json(
                                jf,
                                api_source,
                                "admin",
                                api_group_slug=group_slug,
                                api_group_label=group_label,
                                api_group_pos=group_pos,
                            )
                        except FatalLLMError:
                            raise
                        except Exception as exc:
                            self._record_failure(f"api/{group_slug}/{api_source}/{jf.name}", exc)

            tech_root = project_dir / "backend" / "technical"
            if tech_root.is_dir():
                self.process_technical_dir(tech_root)