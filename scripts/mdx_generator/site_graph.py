from __future__ import annotations

import hashlib
import json
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .config import CATEGORY_ORDER, GENERIC_JSON_STEMS, POISON_PAGE_TITLES
from .preprocessor import clean_page_title, load_and_check_json_file, slugify

_LEADING_NUM_RE = re.compile(r"^\d+[-_\s]+")
_FOLDER_SUFFIX_RE = re.compile(
    r"[-_\s]+(?:govcon[-_\s]*360(?:[-_\s]*(?:internal|public(?:[-_\s]*site)?))?(?:[-_\s]*lif[a-z]*)?|asponte[-_\s]*technology[-_\s]*inc|liferay)[-_\s]*$",
    re.IGNORECASE,
)
_DATA_SIDEBAR_PREFIX_RE = re.compile(r"^data\s+sidebar\s+", re.IGNORECASE)
_WORKFLOW_SUFFIX_RE = re.compile(r"[-_\s]+workflow$", re.IGNORECASE)
_POISON_SUBSTRINGS = ("404", "page not found", "access denied", "403 forbidden", "500 internal server error")


@dataclass
class PlannedDoc:
    json_path: Path
    route: str
    title: str
    category_slug: str          # May be 1-level ("market-intel") or 2-level ("market-intel/vehicle")
    category_label: str         # Leaf category label ("Vehicle")
    doc_slug: str
    rel_doc_path: str           # e.g. "market-intel/vehicle/classifications.mdx"
    parent_category_slug: str = ""
    parent_category_label: str = ""
    position: int = 0           # Explicit sidebar_position within its folder
    section_position: int = 50  # Explicit _category_.json position for top-level section
    category_trail: list[tuple[str, str, int]] = field(default_factory=list)  # [(rel_dir, label, pos), ...]
    is_dropdown_only: bool = False
    is_modal_overlay: bool = False
    screenshot_path: Path | None = None


def normalize_route_path(raw_url: str) -> str:
    if not raw_url:
        return ""
    parsed = urlparse(raw_url.strip())
    path = parsed.path if parsed.scheme else raw_url.strip()
    path = path.split("?", 1)[0].split("#", 1)[0].strip()
    if not path:
        return "/"
    if not path.startswith("/"):
        path = "/" + path
    return path.rstrip("/") or "/"


_ACRONYM_TITLE_MAP: dict[str, str] = {
    "b2b": "B2B",
    "b2c": "B2C",
    "b2g": "B2G",
    "naics": "NAICs",
    "pscs": "PSCs",
    "sics": "SICs",
    "sins": "SINs",
    "api": "API",
    "apis": "APIs",
    "faq": "FAQ",
    "faqs": "FAQs",
    "sso": "SSO",
    "uei": "UEI",
    "cage": "CAGE",
    "pdf": "PDF",
    "csv": "CSV",
    "url": "URL",
    "urls": "URLs",
    "id": "ID",
    "ids": "IDs",
    "dod": "DoD",
    "sam": "SAM",
    "gsa": "GSA",
    "rfp": "RFP",
    "rfq": "RFQ",
    "rfi": "RFI",
    "far": "FAR",
    "dfars": "DFARS",
    "nudd": "NUDD",
}


def _normalize_acronyms(text: str) -> str:
    """Preserve canonical casing for acronyms like B2B, NAICs, PSCs, SICs, SINs, API."""
    if not text:
        return text
    return re.sub(
        r"\b([A-Za-z0-9]+)\b",
        lambda m: _ACRONYM_TITLE_MAP.get(m.group(1).lower(), m.group(1)),
        text,
    )


def _title_from_slug_name(raw_name: str) -> str:
    """Turn '047-data-sidebar-classifications' or '001-b2b-clients' into clean Title Case."""
    name = _LEADING_NUM_RE.sub("", (raw_name or "").strip())
    prev = None
    while prev != name:
        prev = name
        name = _FOLDER_SUFFIX_RE.sub("", name).strip("-_ ")
    if not name or name.lower() in GENERIC_JSON_STEMS:
        return ""
    titled = " ".join(
        _ACRONYM_TITLE_MAP.get(w.lower(), w.capitalize() if w.islower() else w)
        for w in re.split(r"[-_\s]+", name)
        if w
    )
    return _normalize_acronyms(titled)


# Keep backward-compatible alias
_title_from_folder_name = _title_from_slug_name


def _strip_parent_prefix(label: str, group_title: str) -> str:
    """Strip a repeated parent folder prefix from a child label (e.g. 'Invoices And Payment Upload Invoice' -> 'Upload Invoice')."""
    if not label or not group_title:
        return label
    g_words = [w for w in re.split(r"[\s&/_-]+", group_title.lower()) if w and w != "and"]
    l_tokens = re.findall(r"[A-Za-z0-9]+", label)
    if not g_words or len(l_tokens) <= len(g_words):
        return label

    # Match leading tokens of label against group_title words (allowing singular/plural & optional 'and')
    li = 0
    gi = 0
    while gi < len(g_words) and li < len(l_tokens):
        lt = l_tokens[li].lower()
        if lt == "and":
            li += 1
            continue
        gw = g_words[gi]
        if lt == gw or lt.rstrip("s") == gw.rstrip("s"):
            li += 1
            gi += 1
        else:
            return label
    if gi < len(g_words):
        return label
    # Also drop a redundant connector word like "Modal" right after the repeated parent prefix
    if li < len(l_tokens) and l_tokens[li].lower() in ("modal", "tab", "page"):
        li += 1
    if li >= len(l_tokens):
        return label
    # Slice the original label from the start of the first remaining token
    m = re.search(
        r"^(?:.*?\b" + re.escape(l_tokens[li - 1]) + r"\b[\s\-–—:/]*)",
        label,
        flags=re.IGNORECASE,
    )
    remainder = label[m.end():].strip() if m else " ".join(l_tokens[li:])
    return _normalize_acronyms(remainder) if remainder else label


_CONTAINS_ID_RE = re.compile(r"^contains\s+[A-Z0-9_-]{5,}$", re.IGNORECASE)
_CATEGORY_VALUE_RE = re.compile(r"^category\s+([^;]+?);\s*value\b.*$", re.IGNORECASE)
_UI_WORD_CASE_RE = re.compile(r"\b(panel|filters?|dialog|dropdown|modal|tab|search|export)\b", re.IGNORECASE)


def _clean_interaction_label(raw_label: str) -> str:
    """Turn verbose crawler test-action labels into clean, human-readable sidebar titles.

    Examples:
      'Contains HT940216C0001' -> 'Keyword Search'
      'Category Vehicle; Value (38USC1720)' -> 'Filter by Vehicle'
      'Save Filter dialog; Category Vehicle; Value (38USC1720)' -> 'Save Filter Dialog'
      'Apply Filters; NAICs Code 236220 (...)' -> 'Apply Filters'
      'Open Export panel' -> 'Export Panel'
      'Open More filters' -> 'More Filters'
    """
    label = (raw_label or "").strip()
    if not label:
        return ""
    if _CONTAINS_ID_RE.match(label):
        return "Keyword Search"
    m_cat = _CATEGORY_VALUE_RE.match(label)
    if m_cat:
        cat_name = m_cat.group(1).strip()
        return f"Filter by {cat_name}"
    if ";" in label:
        label = label.split(";", 1)[0].strip()
    label = re.sub(r"^open\s+", "", label, flags=re.IGNORECASE).strip()
    label = _UI_WORD_CASE_RE.sub(lambda m: m.group(1).capitalize(), label)
    return _normalize_acronyms(label)


def _clean_subtab_title(raw_label: str, group_title: str) -> str:
    """Clean sub-tab labels inside a grouped folder (e.g. 'Invoices And Payment Upload Invoice' -> 'Upload Invoice')."""
    label = _DATA_SIDEBAR_PREFIX_RE.sub("", (raw_label or "").strip()).strip()
    label = _clean_interaction_label(label)
    if not label:
        return f"{group_title} Overview"
    if label.lower() == group_title.lower():
        return f"{group_title} Overview"
    if label.lower() == "on the same page":
        return "Section Navigation"
    return _strip_parent_prefix(label, group_title)


def _is_poison_page(title: str, route: str, raw_title: str) -> bool:
    for text in (title, route, raw_title):
        low = (text or "").strip().lower()
        if low in POISON_PAGE_TITLES or any(sub in low for sub in _POISON_SUBSTRINGS):
            return True
    return False


def _extract_first_h1(rec: dict[str, Any]) -> str:
    headings = rec.get("headings")
    if isinstance(headings, dict):
        for level in ("h1", "h2"):
            items = headings.get(level) or []
            for h in items:
                if isinstance(h, str) and h.strip():
                    return h.strip()
    elif isinstance(headings, list):
        for h in headings:
            if isinstance(h, str) and h.strip():
                return h.strip()
    return ""


def _extract_raw_url(jf: Path, rec: dict[str, Any]) -> str:
    """Read URL from top-level fields OR nested `pageInfo.url` / `seo.canonical`."""
    page_info = rec.get("pageInfo") if isinstance(rec.get("pageInfo"), dict) else {}
    seo = rec.get("seo") if isinstance(rec.get("seo"), dict) else {}
    return str(
        rec.get("pageUrl")
        or rec.get("url")
        or rec.get("route")
        or page_info.get("url")
        or seo.get("canonical")
        or f"/{jf.parent.name}"
    )


def _extract_raw_title(jf: Path, rec: dict[str, Any]) -> str:
    """Read title from top-level fields, `pageInfo.title`, `seo.openGraph.title`, `h1`, or filename/folder."""
    page_info = rec.get("pageInfo") if isinstance(rec.get("pageInfo"), dict) else {}
    seo = rec.get("seo") if isinstance(rec.get("seo"), dict) else {}
    og = seo.get("openGraph") if isinstance(seo.get("openGraph"), dict) else {}

    named_slug = _title_from_slug_name(jf.stem) or _title_from_slug_name(jf.parent.name) or "Overview"
    candidates = [
        rec.get("pageHeading"),
        rec.get("pageTitle"),
        rec.get("title"),
        page_info.get("title"),
        og.get("title"),
        _extract_first_h1(rec),
        named_slug,
    ]
    for cand in candidates:
        if not cand or not isinstance(cand, str):
            continue
        cleaned = clean_page_title(cand, named_slug)
        if cleaned and cleaned.lower() not in GENERIC_JSON_STEMS:
            return cleaned
    return named_slug


def infer_category(route: str, title: str, nav_route_to_cat: dict[str, str]) -> tuple[str, str]:
    """Assign a page to its module category using navigation tree first, then route/title heuristics."""
    norm = normalize_route_path(route)
    low_title = title.lower()

    if norm == "/dashboard":
        return "dashboard", "Dashboard"
    if norm in ("/downloads", "/download-exports", "/contact-us"):
        return "reference", CATEGORY_ORDER["reference"][0]
    if norm in (
        "/", "/home", "/login", "/sign-in", "/signin", "/sign-up", "/signup",
        "/register", "/auth", "/forgot-password", "/reset-password",
    ) or any(k in norm for k in ("/sign-in", "/sign-up", "/signup", "/login", "/auth", "/forgot-password", "/reset-password")):
        return "getting-started", "Getting Started"
    if low_title in ("signing in", "finding your way around", "homepage", "home") or any(
        k in low_title for k in ("sign in", "sign-in", "sign up", "sign-up", "log in", "login", "reset password", "forgot password")
    ):
        return "getting-started", "Getting Started"

    if norm in nav_route_to_cat:
        cat_slug = nav_route_to_cat[norm]
        label = CATEGORY_ORDER.get(cat_slug, (cat_slug.replace("-", " ").title(), 50))[0]
        return cat_slug, label

    if norm.startswith("/solutions"):
        return "solutions-for", "Solutions"
    if norm.startswith("/features"):
        return "features", "Features"
    if any(k in norm for k in ("clause", "wage")):
        return "contracts", CATEGORY_ORDER["contracts"][0]
    if norm in ("/glossary", "/naics", "/pscs", "/sins", "/sics", "/portal-terminology") or any(
        k in norm for k in ("glossary", "naics", "psc", "terminology")
    ):
        return "reference", CATEGORY_ORDER["reference"][0]
    if any(k in norm for k in ("lead", "find-and-nurture", "recompete", "procurement-notice", "capture")):
        return "lead-prospector", CATEGORY_ORDER["lead-prospector"][0]
    if norm.startswith("/data/") or any(k in norm for k in ("award", "solicitation", "vendor", "agenc", "people", "vehicle")):
        return "market-intel", CATEGORY_ORDER["market-intel"][0]
    if norm == "/contact-us":
        return "reference", CATEGORY_ORDER["reference"][0]
    if any(k in norm for k in ("opportunit", "account", "/contacts", "business-overview", "company-detail", "new-client")):
        return "business-development", CATEGORY_ORDER["business-development"][0]
    if any(k in norm for k in ("partner", "teaming", "deal")):
        return "teaming-partnerships", CATEGORY_ORDER["teaming-partnerships"][0]
    if any(k in norm for k in ("proposal", "rfp")):
        return "proposals", CATEGORY_ORDER["proposals"][0]
    if any(k in norm for k in ("contract",)):
        return "contracts", CATEGORY_ORDER["contracts"][0]
    if any(k in norm for k in ("user", "admin", "notification", "company-information", "saved-filter", "analytics")):
        return "administration", CATEGORY_ORDER["administration"][0]

    return "general", CATEGORY_ORDER["general"][0]


def _extract_nav_categories(raw: dict[str, Any]) -> dict[str, str]:
    """Read dropdown-toggle -> dropdown-item pairs from crawled navigation arrays."""
    mapping: dict[str, str] = {}
    for nav in raw.get("navigation") or []:
        if not isinstance(nav, dict):
            continue
        current_cat = ""
        for lnk in nav.get("links") or []:
            if not isinstance(lnk, dict):
                continue
            cls = (lnk.get("className") or "").lower()
            text = (lnk.get("text") or "").strip()
            href = normalize_route_path(lnk.get("href") or "")
            if "dropdown-toggle" in cls and text:
                current_cat = slugify(text)
            elif "dropdown-item" in cls and current_cat and href and href != "/":
                mapping[href] = current_cat
    return mapping


def build_site_graph(json_files: list[Path]) -> tuple[list[PlannedDoc], dict[str, str]]:
    """Pass 1: Resolve titles/routes, filter 404s, and group multi-tab/wizard pages into subfolders."""
    nav_route_to_cat: dict[str, str] = {}
    raw_records: list[tuple[Path, dict[str, Any]]] = []

    for jf in json_files:
        try:
            raw = load_and_check_json_file(jf)
        except Exception:
            continue
        if isinstance(raw, dict):
            nav_route_to_cat.update(_extract_nav_categories(raw))
            raw_records.append((jf, raw))

    # Pass A: Extract base title, route, category, and filename label
    prelim: list[dict[str, Any]] = []
    group_counts: Counter[tuple[str, str]] = Counter()
    seen_captures: set[tuple[str, str, str]] = set()
    for jf, rec in raw_records:
        page_info = rec.get("pageInfo") if isinstance(rec.get("pageInfo"), dict) else {}
        raw_title_str = str(rec.get("pageHeading") or rec.get("pageTitle") or rec.get("title") or page_info.get("title") or "")
        title = _extract_raw_title(jf, rec)
        route = normalize_route_path(_extract_raw_url(jf, rec))
        if _is_poison_page(title, route, raw_title_str):
            continue

        file_label = _title_from_slug_name(jf.stem) or _title_from_slug_name(jf.parent.name)
        cat_slug, cat_label = infer_category(route, title, nav_route_to_cat)
        # Skip exact duplicate crawl captures (e.g. 001-home-... and 002-home-... with same title & label)
        cap_key = (cat_slug, title.lower(), (file_label or "").lower())
        if cap_key in seen_captures:
            continue
        seen_captures.add(cap_key)
        group_counts[(cat_slug, title.lower())] += 1
        prelim.append({
            "jf": jf,
            "route": route,
            "base_title": title,
            "file_label": file_label,
            "cat_slug": cat_slug,
            "cat_label": cat_label,
        })

    planned: list[PlannedDoc] = []
    used_rel_paths: set[str] = set()
    used_titles_per_folder: dict[str, set[str]] = defaultdict(set)
    route_to_rel_path: dict[str, str] = {}

    for item in prelim:
        jf: Path = item["jf"]
        route: str = item["route"]
        base_title: str = item["base_title"]
        file_label: str = item["file_label"]
        parent_cat_slug: str = item["cat_slug"]
        parent_cat_label: str = item["cat_label"]

        # When 2+ screens share the same parent title in a category (e.g. 5 Vehicle sidebar tabs or
        # 6 Accounts wizard steps), group them into `<parent_cat_slug>/<entity-slug>/` with clean sub-titles.
        is_grouped = group_counts[(parent_cat_slug, base_title.lower())] > 1
        if is_grouped:
            sub_slug = slugify(base_title)
            effective_cat_slug = f"{parent_cat_slug}/{sub_slug}"
            effective_cat_label = base_title
            final_title = _clean_subtab_title(file_label, base_title) if file_label else f"{base_title} Overview"
            doc_slug = slugify(final_title)
        else:
            effective_cat_slug = parent_cat_slug
            effective_cat_label = parent_cat_label
            final_title = base_title
            doc_slug = slugify(final_title if route == "/" else route.split("/")[-1])

        # Normalize auth/homepage titles so they are clean and never duplicate the Welcome index
        low_ft = final_title.lower()
        if effective_cat_slug == "getting-started":
            if low_ft == "welcome" or (route in ("/", "/home") and low_ft in ("welcome", "home", "govcon360")):
                final_title = "Homepage"
                doc_slug = "homepage"
            elif low_ft.startswith("sign in to ") or low_ft in ("auth", "login", "sign in"):
                final_title = "Sign In"
                doc_slug = "sign-in"
            elif low_ft in ("sign up", "signup", "register"):
                final_title = "Sign Up"
                doc_slug = "sign-up"

        # Deduplicate repeated crawl captures of the exact same screen in the same folder
        # (eliminates duplicate "Vehicle Overview (2)", "Notifications Overview (2)", etc.)
        folder_titles = used_titles_per_folder[effective_cat_slug]
        if final_title.lower() in folder_titles:
            if is_grouped and (final_title.endswith("Overview") or route in route_to_rel_path):
                continue
            n = 2
            while f"{final_title} ({n})".lower() in folder_titles:
                n += 1
            final_title = f"{final_title} ({n})"
        folder_titles.add(final_title.lower())

        rel_path = f"{effective_cat_slug}/{doc_slug}.mdx"
        if rel_path in used_rel_paths:
            cand = doc_slug
            n = 2
            while f"{effective_cat_slug}/{cand}.mdx" in used_rel_paths:
                cand = f"{doc_slug}-{n}"
                n += 1
            doc_slug = cand
            rel_path = f"{effective_cat_slug}/{doc_slug}.mdx"

        used_rel_paths.add(rel_path)
        route_to_rel_path.setdefault(route, rel_path)
        planned.append(
            PlannedDoc(
                json_path=jf,
                route=route,
                title=final_title,
                category_slug=effective_cat_slug,
                category_label=effective_cat_label,
                doc_slug=doc_slug,
                rel_doc_path=rel_path,
                parent_category_slug=parent_cat_slug if is_grouped else "",
                parent_category_label=parent_cat_label if is_grouped else "",
            )
        )

    return planned, route_to_rel_path


def compute_relative_doc_link(from_rel_path: str, to_rel_path: str) -> str:
    """Compute a Docusaurus-valid relative link between two .mdx files in different category folders."""
    from_dir = os.path.dirname(from_rel_path) or "."
    rel = os.path.relpath(to_rel_path, start=from_dir).replace("\\", "/")
    if not rel.startswith("."):
        rel = "./" + rel
    return rel


def build_welcome_mdx(portal_label: str, planned_docs: list[PlannedDoc], root_slug: bool = False) -> str:
    """Auto-generate a clean Welcome landing page mirroring the sidebar's direct hierarchy."""
    # Key by lowercased top_label so casing differences ("Getting started" vs "Getting Started") never split sections
    by_top_norm: dict[str, tuple[str, int, list[PlannedDoc]]] = {}
    # For multi-module workspace wrappers ("Dashboard" in Admin, "Explore" in Client):
    # wrapper_key -> {mod_label -> (mod_pos, {child_label -> (child_pos, first_rel_path)})}
    wrapper_modules: dict[str, dict[str, tuple[int, dict[str, tuple[int, str]]]]] = defaultdict(dict)
    wrapper_direct_pages: dict[str, list[tuple[int, str, str]]] = defaultdict(list)

    for doc in planned_docs:
        if doc.category_trail:
            top_label, top_pos = doc.category_trail[0][1], doc.category_trail[0][2]
        else:
            top_label = doc.parent_category_label or doc.category_label
            top_pos = doc.section_position
        tkey = top_label.strip().lower()
        if tkey not in by_top_norm:
            canonical_label = "Getting Started" if tkey == "getting started" else top_label
            by_top_norm[tkey] = (canonical_label, top_pos, [])
        by_top_norm[tkey][2].append(doc)

        if tkey in ("dashboard", "explore"):
            if len(doc.category_trail) >= 2:
                mod_label, mod_pos = doc.category_trail[1][1], doc.category_trail[1][2]
                if mod_label not in wrapper_modules[tkey]:
                    wrapper_modules[tkey][mod_label] = (mod_pos, {})
                children_map = wrapper_modules[tkey][mod_label][1]
                if len(doc.category_trail) >= 3:
                    child_label, child_pos = doc.category_trail[2][1], doc.category_trail[2][2]
                else:
                    child_label, child_pos = doc.title, doc.position
                children_map.setdefault(child_label, (child_pos, doc.rel_doc_path))
            else:
                wrapper_direct_pages[tkey].append((doc.position, doc.title, doc.rel_doc_path))

    lines = [
        "---",
        f'title: "Welcome to {portal_label}"',
        'sidebar_label: "Welcome"',
        "sidebar_position: 0",
    ]
    if root_slug:
        lines.append('slug: "/"')
    lines += [
        f'description: "Documentation home for {portal_label}."',
        "---",
        "",
        f"{portal_label} brings federal market data, capture workflows, and team collaboration into one portal.",
        "",
        "## Start here",
        "",
    ]

    # Keep "Start here" concise and non-redundant: link Home if present, otherwise Sign In / Dashboard
    start_docs: list[PlannedDoc] = list(by_top_norm["home"][2]) if "home" in by_top_norm else []
    if not start_docs:
        for pref_route in ("/sign-in", "/login", "/dashboard"):
            match = next(
                (d for d in planned_docs if d.route == pref_route or d.doc_slug in ("sign-in", "dashboard")),
                None,
            )
            if match is not None:
                start_docs = [match]
                break
    if not start_docs and planned_docs:
        start_docs = planned_docs[:1]
    for doc in start_docs:
        lines.append(f"- [{doc.title}](./{doc.rel_doc_path})")

    lines += ["", "## Sections", ""]

    for tkey, (top_label, _top_pos, docs) in sorted(by_top_norm.items(), key=lambda kv: (kv[1][1], kv[1][0].lower())):
        if tkey == "home":
            continue
        lines.append(f"### {top_label}")
        lines.append("")
        # Render multi-module workspace format for Admin "Dashboard" or Client "Explore" (has 3-level trails or direct dashboard page)
        is_multi_module_wrapper = (
            tkey == "dashboard"
            or (
                tkey == "explore"
                and any(len(d.category_trail) >= 3 for d in docs)
            )
        )
        if is_multi_module_wrapper and (wrapper_modules.get(tkey) or wrapper_direct_pages.get(tkey)):
            # Emit direct top-level pages inside the wrapper first (e.g. Dashboard inside Explore)
            for _dpos, d_title, d_path in sorted(wrapper_direct_pages.get(tkey, []), key=lambda x: (x[0], x[1].lower())):
                lines.append(f"- [{d_title}](./{d_path})")
            for mod_label, (_mpos, children_map) in sorted(wrapper_modules[tkey].items(), key=lambda kv: (kv[1][0], kv[0].lower())):
                ordered_children = sorted(children_map.items(), key=lambda kv: (kv[1][0], kv[0].lower()))
                links_str = ", ".join(f"[{c_lbl}](./{c_path})" for c_lbl, (_cpos, c_path) in ordered_children)
                lines.append(f"- **{mod_label}**: {links_str}")
        else:
            # Group by direct child folder if nested, otherwise list direct pages
            direct_map: dict[str, tuple[int, str]] = {}
            for d in docs:
                if len(d.category_trail) >= 2:
                    c_lbl, c_pos = d.category_trail[1][1], d.category_trail[1][2]
                else:
                    c_lbl, c_pos = d.title, d.position
                direct_map.setdefault(c_lbl, (c_pos, d.rel_doc_path))
            for c_lbl, (_cpos, c_path) in sorted(direct_map.items(), key=lambda kv: (kv[1][0], kv[0].lower())):
                lines.append(f"- [{c_lbl}](./{c_path})")
        lines.append("")

    return "\n".join(lines)


_EMOJI_PREFIX_RE = re.compile(r"^[\W_]+")
_AUTH_FLOW_ORDER = [
    ("homepage", 1),
    ("home", 1),
    ("sign up", 2),
    ("signup", 2),
    ("sign in", 3),
    ("login", 3),
    ("log in", 3),
    ("forgot password", 4),
    ("reset password", 5),
    ("change password", 5),
    ("dashboard", 6),
    ("download", 7),
]


def _auth_sort_rank(title: str, route: str, fallback: int) -> tuple[int, int]:
    low_t = (title or "").strip().lower()
    low_r = (route or "").strip().lower()
    for kw, rank in _AUTH_FLOW_ORDER:
        if kw in low_t or kw.replace(" ", "-") in low_r:
            return (rank, fallback)
    return (50, fallback)


_FILE_EXT_TAIL_RE = re.compile(r"\.(?:png|jpe?g|webp|gif|json|html?)$", re.IGNORECASE)
_CAPTURE_NUM_PREFIX_RE = re.compile(r"^(?:0\d+|\d{3,})[-_\s]+")
_TRAILING_BADGE_COUNT_RE = re.compile(r"\s*\(\s*\d+\s*\)\s*$")


def _clean_nav_label(raw: str, fallback: str = "Overview") -> str:
    base = _FILE_EXT_TAIL_RE.sub("", (raw or "").strip())
    base = _CAPTURE_NUM_PREFIX_RE.sub("", base).strip()
    cleaned = clean_page_title(base, fallback)
    cleaned = _EMOJI_PREFIX_RE.sub("", cleaned).strip()
    cleaned = _CAPTURE_NUM_PREFIX_RE.sub("", cleaned).strip()
    cleaned = _FILE_EXT_TAIL_RE.sub("", cleaned).strip()
    cleaned = _TRAILING_BADGE_COUNT_RE.sub("", cleaned).strip()
    if cleaned and "-" in cleaned and cleaned == cleaned.lower():
        cleaned = " ".join(w.capitalize() for w in cleaned.split("-") if w)
    cleaned = re.sub(r"\bOpportunties\b", "Opportunities", cleaned, flags=re.IGNORECASE)
    cleaned = _normalize_acronyms(cleaned)
    return cleaned or fallback


_IGNORED_NAV_MENU_LABELS = frozenset({
    "quick links", "control menu", "product menu", "pagination", "breadcrumb",
})
_HOME_SCREENSHOT_CANDIDATES = (
    "home-menu.png", "home-menu.jpg", "home-menu.jpeg", "home-menu.webp",
    "portal-home.png", "portal-home.jpg",
    "dashboard-home.png", "dashboard-home.jpg",
    "menu.png", "menu.jpg",
)


def _is_admin_or_edit_url(url: str) -> bool:
    low = (url or "").lower()
    return any(tok in low for tok in ("p_l_mode=edit", "/control_panel/", "p_p_auth=", "edit_layout"))


def _load_v2_navigation_flow(input_dir: Path) -> dict[str, Any] | None:
    """Locate and load a schemaVersion 2.x navigation-flow.json inside `<input_dir>/navigation/`."""
    nav_dir = input_dir / "navigation"
    if not nav_dir.is_dir():
        return None
    candidates: list[Path] = []
    primary = nav_dir / "navigation-flow.json"
    if primary.is_file():
        candidates.append(primary)
    for jf in sorted(nav_dir.glob("*.json")):
        if jf not in candidates and jf.name.lower() != "documentation-structure.json":
            candidates.append(jf)
    for cand in candidates:
        try:
            data = load_and_check_json_file(cand)
        except Exception:
            continue
        if (
            isinstance(data, dict)
            and str(data.get("schemaVersion") or "").strip().startswith("2")
            and isinstance(data.get("pages"), list)
        ):
            return data
    return None


def _edge_endpoints(edge: dict[str, Any]) -> tuple[str, str]:
    """Extract (source_page_id, target_page_id) across common v2.0 relationship key names."""
    src = (
        edge.get("fromPageId")
        or edge.get("sourcePageId")
        or edge.get("from")
        or edge.get("source")
        or ""
    )
    dst = (
        edge.get("toPageId")
        or edge.get("targetPageId")
        or edge.get("to")
        or edge.get("target")
        or ""
    )
    return str(src).strip(), str(dst).strip()


def find_portal_home_screenshot(input_dir: Path) -> Path | None:
    """Locate the portal's post-login home/dashboard screenshot for 1-shot Vision menu discovery."""
    for name in _HOME_SCREENSHOT_CANDIDATES:
        for base in (input_dir, input_dir / "navigation"):
            cand = base / name
            if cand.is_file():
                return cand

    # Check v1 crawling-history.json for the first post-login page screenshot
    hist_path = input_dir / "navigation" / "crawling-history.json"
    if hist_path.is_file():
        try:
            hist = load_and_check_json_file(hist_path)
            for ev in (hist.get("events") or []) if isinstance(hist, dict) else []:
                if not isinstance(ev, dict):
                    continue
                url = normalize_route_path(str(ev.get("url") or ""))
                if url in ("/", "/login", "/sign-in", "/sign-up", "/signup", "/reset-password", "/forgot-password"):
                    continue
                shot_rel = str(ev.get("screenshotPath") or ev.get("screenshot") or "")
                if shot_rel:
                    cand = input_dir / Path(shot_rel)
                    if cand.is_file():
                        return cand
        except Exception:
            pass

    # Check v2.0 navigation-flow.json for the first visited home/post-login screenshot
    nav_v2 = _load_v2_navigation_flow(input_dir)
    if nav_v2 is not None:
        is_public = str(nav_v2.get("portal") or "").strip().lower() in ("public", "govcon360")
        auth_skip = {"/login", "/sign-in", "/sign-up", "/signup", "/reset-password", "/forgot-password"}
        if not is_public:
            auth_skip.add("/")
        for page in nav_v2.get("pages") or []:
            if not isinstance(page, dict) or not page.get("visited"):
                continue
            route = normalize_route_path(str(page.get("url") or ""))
            if route in auth_skip:
                continue
            for cap in page.get("captures") or []:
                if not isinstance(cap, dict):
                    continue
                shot_rel = str(cap.get("screenshotPath") or "")
                if shot_rel:
                    cand = input_dir / Path(shot_rel)
                    if cand.is_file():
                        return cand

    # Fallback: first image inside pages/001-* or login/004-*
    for pattern in ("pages/001-*/*.png", "pages/001-*/*.jpg", "login/004-*/*.png", "pages/*/*.png"):
        matches = sorted(input_dir.glob(pattern))
        if matches:
            return matches[0]
    return None


def collect_observed_dom_nav(input_dir: Path) -> tuple[list[dict[str, str]], dict[str, str]]:
    """Read observed user-facing nav links from v1 site-hierarchy.json, v2 navigation-flow.json, and crawled DOM menus."""
    observed_links: list[dict[str, str]] = []
    seen_routes: set[str] = set()
    dom_route_to_parent: dict[str, str] = {}

    sh_path = input_dir / "navigation" / "site-hierarchy.json"
    if sh_path.is_file():
        try:
            sh = load_and_check_json_file(sh_path)
            for menu in (sh.get("menus") or []) if isinstance(sh, dict) else []:
                if not isinstance(menu, dict):
                    continue
                m_lbl = str(menu.get("label") or "").strip().lower()
                if m_lbl in _IGNORED_NAV_MENU_LABELS:
                    continue
                for lnk in menu.get("links") or []:
                    if not isinstance(lnk, dict):
                        continue
                    raw_url = str(lnk.get("url") or "")
                    if not raw_url or _is_admin_or_edit_url(raw_url):
                        continue
                    route = normalize_route_path(raw_url)
                    lbl = str(lnk.get("label") or "").strip()
                    if not lbl or lbl.startswith("http") or route in seen_routes:
                        continue
                    seen_routes.add(route)
                    observed_links.append({"label": lbl, "route": route})
        except Exception:
            pass

    # Also read v2.0 navigation-flow.json if present (pages + menu-navigation relationships)
    nav_v2 = _load_v2_navigation_flow(input_dir)
    if nav_v2 is not None:
        page_by_id: dict[str, dict[str, Any]] = {}
        for page in nav_v2.get("pages") or []:
            if not isinstance(page, dict):
                continue
            pid = str(page.get("pageId") or "").strip()
            if pid:
                page_by_id[pid] = page
            raw_url = str(page.get("url") or "")
            if not raw_url or _is_admin_or_edit_url(raw_url):
                continue
            if str(page.get("sourceType") or "app").lower() == "system":
                continue
            route = normalize_route_path(raw_url)
            lbl = _clean_nav_label(str(page.get("discoveryLabel") or page.get("title") or ""), "")
            if lbl and not lbl.startswith("http") and route not in seen_routes:
                seen_routes.add(route)
                observed_links.append({"label": lbl, "route": route})

        for rel in nav_v2.get("relationships") or []:
            if not isinstance(rel, dict):
                continue
            action_type = str(rel.get("actionType") or "").strip().lower()
            if action_type and action_type != "menu-navigation":
                continue
            src_id, dst_id = _edge_endpoints(rel)
            src_page = page_by_id.get(src_id)
            dst_page = page_by_id.get(dst_id)
            if not src_page or not dst_page or src_page.get("visited"):
                continue
            src_route = normalize_route_path(str(src_page.get("url") or ""))
            dst_route = normalize_route_path(str(dst_page.get("url") or ""))
            if src_route in ("/", "/home") or not dst_route or dst_route == "/":
                continue
            src_lbl = _clean_nav_label(str(src_page.get("discoveryLabel") or src_page.get("title") or ""), "")
            if src_lbl:
                dom_route_to_parent.setdefault(dst_route, slugify(src_lbl))

    # Also scan up to 15 crawled page JSONs for Bootstrap/Liferay dropdown-toggle -> dropdown-item pairs
    pages_dir = input_dir / "pages"
    if pages_dir.is_dir():
        for jf in sorted(pages_dir.rglob("*.json"))[:15]:
            try:
                raw = load_and_check_json_file(jf)
                if isinstance(raw, dict):
                    dom_route_to_parent.update(_extract_nav_categories(raw))
            except Exception:
                continue

    return observed_links, dom_route_to_parent


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def load_or_build_portal_structure(input_dir: Path, compiler: Any | None = None) -> dict[str, Any]:
    """Load cached `.portal-structure.json`, or run 1-shot Vision + DOM nav fusion and cache it."""
    cache_path = input_dir / ".portal-structure.json"
    home_shot = find_portal_home_screenshot(input_dir)
    shot_hash = _sha256_file(home_shot) if home_shot and home_shot.is_file() else "no-screenshot"
    observed_links, dom_route_to_parent = collect_observed_dom_nav(input_dir)

    # 1. Reuse cache when screenshot hash matches OR developer set manual_override=true
    if cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(cached, dict) and isinstance(cached.get("menus"), list):
                if cached.get("manual_override") or cached.get("screenshot_sha256") == shot_hash:
                    return cached
        except Exception:
            pass

    menus: list[dict[str, Any]] = []
    source = "dom-fallback"

    # 2. Try 1-shot Vision discovery on home screenshot (skipped in mock mode or if no screenshot)
    if home_shot and compiler is not None and not getattr(compiler, "mock_mode", True):
        extractor = getattr(compiler, "extract_portal_menu_structure_sync", None)
        if callable(extractor):
            vision_menus = extractor(home_shot, observed_links)
            if vision_menus:
                source = "vision+dom"
                for idx, item in enumerate(vision_menus, start=1):
                    lbl = _clean_nav_label(str(item.get("label") or ""), f"Section {idx}")
                    slug = slugify(lbl)
                    routes = [normalize_route_path(r) for r in (item.get("routes") or []) if r]
                    # Fuse any DOM dropdown child routes whose parent slug matches this Vision menu
                    for child_route, parent_slug in dom_route_to_parent.items():
                        if parent_slug == slug and child_route not in routes:
                            routes.append(child_route)
                    menus.append({"label": lbl, "slug": slug, "order": idx, "routes": list(dict.fromkeys(routes))})

    # 3. Deterministic DOM fallback (0 hardcoded portal names) if Vision didn't run
    if not menus and dom_route_to_parent:
        grouped: dict[str, list[str]] = {}
        for child_route, parent_slug in dom_route_to_parent.items():
            grouped.setdefault(parent_slug, []).append(child_route)
        for idx, (p_slug, routes) in enumerate(grouped.items(), start=1):
            menus.append({
                "label": _title_from_slug_name(p_slug) or p_slug.title(),
                "slug": p_slug,
                "order": idx,
                "routes": list(dict.fromkeys(routes)),
            })

    structure = {
        "source": source,
        "home_screenshot": str(home_shot.relative_to(input_dir)).replace("\\", "/") if home_shot else "",
        "screenshot_sha256": shot_hash,
        "manual_override": False,
        "menus": menus,
    }
    if menus:
        try:
            cache_path.write_text(json.dumps(structure, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except Exception:
            pass
    return structure


def _match_menu_from_blueprint(
    *,
    route: str,
    label: str,
    path_str: str,
    menus: list[dict[str, Any]],
) -> tuple[str, str, int] | None:
    """Dynamically match a page or dropdown capture to a Vision/DOM-discovered menu item."""
    if not menus:
        return None
    norm_r = normalize_route_path(route)
    lbl_slug = slugify(label) if label else ""
    stem_slug = slugify(re.sub(r"^\d+[-_]+", "", Path(path_str).stem)) if path_str else ""

    # Pass 1: Exact route match
    for m in menus:
        if norm_r and norm_r in (m.get("routes") or []):
            return m["slug"], m["label"], int(m.get("order", 50))

    # Pass 2: Dropdown capture or slug/label prefix match (e.g. "data-management-dropdown" -> "data-management")
    for m in menus:
        ms = m["slug"]
        if not ms:
            continue
        if (
            lbl_slug == ms
            or lbl_slug.startswith(f"{ms}-")
            or stem_slug == ms
            or stem_slug.startswith(f"{ms}-")
            or norm_r.lstrip("/").startswith(ms)
        ):
            return ms, m["label"], int(m.get("order", 50))
    return None


def _is_dropdown_capture(label: str, path_str: str) -> bool:
    low_l = (label or "").strip().lower()
    low_p = Path(path_str).stem.lower() if path_str else ""
    return low_l.endswith("dropdown") or low_p.endswith("-dropdown") or low_p.endswith("_dropdown")


_MODAL_CAPTURE_TOKENS = (
    "modal",
    "dialog",
    "popup",
    "disclaimer",
    "recipient-selected",
    "recipient selected",
    "edit-name",
    "edit name",
    "upload-invoice",
    "upload invoice",
)


def _is_modal_capture(label: str, path_str: str) -> bool:
    low_l = (label or "").strip().lower()
    low_p = Path(path_str).stem.lower() if path_str else ""
    return any(tok in low_l or tok in low_p for tok in _MODAL_CAPTURE_TOKENS)


def _natural_dir_key(p: Path) -> list[Any]:
    return [int(tok) if tok.isdigit() else tok for tok in re.split(r"(\d+)", p.name.lower())]


def _discover_forgot_password_docs(
    input_dir: Path,
    already_seen_jsons: set[Path],
    used_rel_paths: set[str],
    route_to_rel_path: dict[str, str],
) -> list[PlannedDoc]:
    """Discover numbered step folders inside `<portal>/forgot-password/` (e.g. 001-forgot-password .. 004-reset-password)
    and place them as a clean ordered subfolder under `Getting Started > Forgot Password`."""
    fp_dir = input_dir / "forgot-password"
    if not fp_dir.is_dir():
        return []

    step_jsons: list[Path] = []
    for child in sorted(fp_dir.iterdir(), key=_natural_dir_key):
        if not child.is_dir():
            continue
        jsons = sorted(
            (p for p in child.glob("*.json") if p.is_file() and not p.name.lower().endswith("-flow.json")),
            key=_natural_dir_key,
        )
        if jsons:
            step_jsons.append(jsons[0])

    if not step_jsons:
        return []

    docs: list[PlannedDoc] = []
    folder_slug = "getting-started/forgot-password"
    trail = [
        ("getting-started", "Getting Started", 2),
        (folder_slug, "Forgot Password", 3),
    ]
    used_titles: set[str] = set()

    for idx, jp in enumerate(step_jsons, start=1):
        try:
            rp = jp.resolve()
        except OSError:
            rp = jp
        if rp in already_seen_jsons:
            continue
        already_seen_jsons.add(rp)

        # Prefer descriptive numbered folder name (001-forgot-password -> Forgot Password, 002-email-submitted -> Email Submitted)
        step_title = _title_from_slug_name(jp.parent.name) or _title_from_slug_name(jp.stem) or f"Step {idx}"
        if step_title.lower() in used_titles:
            step_title = f"{step_title} ({idx})"
        used_titles.add(step_title.lower())

        doc_slug = slugify(step_title)
        rel_path = f"{folder_slug}/{doc_slug}.mdx"
        if rel_path in used_rel_paths:
            doc_slug = f"{doc_slug}-{idx}"
            rel_path = f"{folder_slug}/{doc_slug}.mdx"
        used_rel_paths.add(rel_path)

        # Read route from JSON if available
        route = f"/forgot-password/{doc_slug}"
        try:
            raw = load_and_check_json_file(jp)
            if isinstance(raw, dict):
                extracted_r = normalize_route_path(_extract_raw_url(jp, raw))
                if extracted_r and extracted_r != "/":
                    route = extracted_r
        except Exception:
            pass
        route_to_rel_path.setdefault(route, rel_path)

        docs.append(
            PlannedDoc(
                json_path=jp,
                route=route,
                title=step_title,
                category_slug=folder_slug,
                category_label="Forgot Password",
                doc_slug=doc_slug,
                rel_doc_path=rel_path,
                parent_category_slug="getting-started",
                parent_category_label="Getting Started",
                position=idx,
                section_position=2,
                category_trail=list(trail),
            )
        )
    return docs


_PUBLIC_ABOUT_ROUTE_TOKENS = (
    "/about",
    "/our-company",
    "/contact",
    "/become-an-affiliate",
    "/affiliate",
    "/collaborate-with-us",
    "/collaborate",
    "/schedule-a-demo",
    "/schedule-demo",
    "/book-a-demo",
    "/privacy-policy",
    "/terms-of-use",
)
_PUBLIC_ABOUT_TITLE_TOKENS = (
    "our company",
    "become an affiliate",
    "collaborate with us",
    "contact us",
    "schedule a demo",
)


def _public_top_section(
    route: str,
    title: str,
    menu_parent_page: dict[str, Any] | None,
    parent_page: dict[str, Any] | None,
    menus: list[dict[str, Any]],
) -> tuple[str, str, int]:
    """Resolve top-level section (slug, label, position) for unauthenticated public portals (no Dashboard wrapper).

    Matches the live GovCon360 public portal navigation order:
    Home -> Solutions For -> Features -> Pricing -> Resources -> About -> Explore (hardcoded for /data/* & /sins).
    """
    norm = normalize_route_path(route)
    low_t = (title or "").strip().lower()

    # 1. Explicit About pages FIRST (so Become an affiliate / Collaborate With Us / Schedule A Demo never land in Explore)
    if any(tok in norm for tok in _PUBLIC_ABOUT_ROUTE_TOKENS) or any(tok in low_t for tok in _PUBLIC_ABOUT_TITLE_TOKENS):
        return "about", "About", 6

    # 2. Explicit route prefixes (hardcodes /data/* and /sins under Explore)
    if norm.startswith("/solutions"):
        return "solutions-for", "Solutions For", 2
    if norm.startswith("/features"):
        return "features", "Features", 3
    if norm.startswith("/pricing") or norm in ("/tier-comparison", "/full-feature"):
        return "pricing", "Pricing", 4
    if norm.startswith("/resources") or norm.startswith("/w/"):
        return "resources", "Resources", 5
    if norm.startswith("/data/") or norm in ("/data", "/sins", "/explore") or norm.startswith("/explore/"):
        return "explore", "Explore", 7

    # 3. Structural menu-navigation parent (e.g. unvisited dropdown header /solutions-for, /features, /about-page-set)
    if menu_parent_page is not None:
        mp_route = normalize_route_path(str(menu_parent_page.get("url") or ""))
        mp_label = _clean_nav_label(
            str(menu_parent_page.get("discoveryLabel") or menu_parent_page.get("title") or ""), ""
        )
        if mp_route.startswith("/solutions") or mp_label.lower().startswith("solution"):
            return "solutions-for", "Solutions For", 2
        if mp_route.startswith("/features") or mp_label.lower() == "features":
            return "features", "Features", 3
        if mp_route.startswith("/pricing") or mp_label.lower() == "pricing":
            return "pricing", "Pricing", 4
        if mp_route.startswith("/resources") or mp_label.lower() == "resources":
            return "resources", "Resources", 5
        if mp_route.startswith("/about") or mp_label.lower() == "about":
            return "about", "About", 6
        if mp_route.startswith("/data") or mp_label.lower() in ("data", "explore"):
            return "explore", "Explore", 7
        if mp_label and mp_route not in ("/", "/home"):
            return slugify(mp_label), mp_label, 20

    # 4. Direct parent page from visit history (e.g. Pricing -> Tier Comparison, Resources -> Blog post)
    if parent_page is not None:
        p_route = normalize_route_path(str(parent_page.get("url") or ""))
        if p_route not in ("/", "/home"):
            return _public_top_section(p_route, str(parent_page.get("title") or ""), None, None, menus)

    # 5. Blueprint match if available
    matched = _match_menu_from_blueprint(route=norm, label=title, path_str="", menus=menus)
    if matched is not None:
        m_slug, m_lbl, m_pos = matched
        if m_slug in ("data", "explore"):
            return "explore", "Explore", 7
        if m_slug not in ("home", "dashboard"):
            return m_slug, m_lbl, m_pos + 1

    return "general", "General", 50


_DATA_RECORD_ID_WF_RE = re.compile(r"^data[-_][a-z]+[-_][a-z0-9]{6,}$", re.IGNORECASE)


def _v2_detail_group_label(page_title: str, primary_json: Path, parent_label: str) -> str:
    """Derive a clean subfolder/page label for a record-detail workflow (e.g. 'Vehicle Detail', 'Award Detail')."""
    # Check explicit *-workflow container folder first (e.g. 044-vehicle-detail-workflow -> Vehicle Detail)
    # Skip folders containing raw record IDs like 'data-award-deac0576rl01830-workflow'.
    for folder_name in (primary_json.parent.parent.name, primary_json.parent.name):
        if "workflow" in folder_name.lower():
            stripped = _WORKFLOW_SUFFIX_RE.sub("", _LEADING_NUM_RE.sub("", folder_name))
            if _DATA_RECORD_ID_WF_RE.match(stripped):
                continue
            nice = _title_from_slug_name(stripped)
            if nice and nice.lower() not in GENERIC_JSON_STEMS and nice.lower() != "detail":
                return nice
    if page_title and page_title.lower() not in (parent_label.lower(), "detail"):
        if page_title.lower().endswith("detail") or page_title.lower().endswith("details"):
            return page_title
        return f"{page_title} Detail"
    singular = parent_label[:-1] if parent_label.lower().endswith("s") and len(parent_label) > 3 else parent_label
    return f"{singular} Detail"


_DATA_DETAIL_ROUTE_RE = re.compile(r"^/data/([a-z0-9-]+)/[^/]+", re.IGNORECASE)


def _extract_detail_entity_stem(vp: dict[str, Any]) -> str:
    """Extract canonical singular entity stem from a detail workflow folder or `/data/<entity>/<id>` route."""
    for cap in vp.get("captures") or []:
        rel = str(cap.get("json_rel") or "")
        for part in Path(rel).parts:
            low = part.lower()
            if "detail-workflow" in low or low.endswith("-detail"):
                cleaned = _LEADING_NUM_RE.sub("", low)
                cleaned = re.sub(r"[-_]+detail(?:[-_]+workflow)?$", "", cleaned).strip("-_ ")
                if cleaned:
                    return slugify(cleaned)
    norm_route = normalize_route_path(vp.get("route") or "")
    m = _DATA_DETAIL_ROUTE_RE.match(norm_route)
    if m:
        seg = slugify(m.group(1))
        seg = re.sub(r"-details?$", "", seg)
        if seg:
            return seg
    title_low = (vp.get("title") or "").strip().lower()
    if title_low.endswith(" detail"):
        stem = slugify(title_low[: -len(" detail")])
        if stem:
            return stem
    return ""


def _stem_matches_entity(stem: str, cand_slug: str) -> bool:
    """Return True when singular detail stem matches a list entity slug (handles plural -s, -es, -y/-ies, clause-library)."""
    if not stem or not cand_slug:
        return False
    if stem == cand_slug or f"{stem}s" == cand_slug or f"{stem}es" == cand_slug:
        return True
    if stem.endswith("y") and f"{stem[:-1]}ies" == cand_slug:
        return True
    if cand_slug.startswith(f"{stem}-"):
        return True
    return False


def _match_detail_workflow_parent_by_stem(
    detail_vp: dict[str, Any],
    visited_pages: list[dict[str, Any]],
    detail_page_ids: set[str],
) -> str | None:
    """Deterministically bind a detail workflow/page to its own list parent by entity stem.

    When the detail page lives under `/data/<entity>/<id>`, prefers a matching `/data/<plural>` parent
    (e.g., `/data/contract/<id>` -> `/data/contracts` rather than `/contracts`).
    """
    stem = _extract_detail_entity_stem(detail_vp)
    if not stem:
        return None
    detail_is_data = normalize_route_path(detail_vp.get("route") or "").startswith("/data/")
    matches: list[tuple[int, str]] = []
    for cand in visited_pages:
        cid = cand["page_id"]
        if cid == detail_vp["page_id"] or cid in detail_page_ids:
            continue
        cand_route = normalize_route_path(cand.get("route") or "")
        title_slug = slugify(cand.get("title") or "")
        route_leaf = slugify(cand_route.split("/")[-1])
        if _stem_matches_entity(stem, title_slug) or _stem_matches_entity(stem, route_leaf):
            prio = 0 if (detail_is_data and cand_route.startswith("/data/")) else 1
            matches.append((prio, cid))
    if not matches:
        return None
    matches.sort(key=lambda item: item[0])
    return matches[0][1]


def _discover_disk_detail_workflows(
    input_dir: Path,
    seen_global_jsons: set[str],
) -> list[dict[str, Any]]:
    """Safety net: discover any `pages/*-detail-workflow/` folders on disk not yet captured by navigation-flow.json."""
    pages_dir = input_dir / "pages"
    if not pages_dir.is_dir():
        return []
    discovered: list[dict[str, Any]] = []
    for wf_dir in sorted(pages_dir.iterdir(), key=_natural_dir_key):
        if not wf_dir.is_dir() or "detail-workflow" not in wf_dir.name.lower():
            continue
        step_jsons = sorted(
            (
                p for p in wf_dir.rglob("*.json")
                if p.is_file()
                and not p.name.lower().endswith("-flow.json")
                and str(p.relative_to(input_dir)).replace("\\", "/") not in seen_global_jsons
            ),
            key=_natural_dir_key,
        )
        if not step_jsons:
            continue
        wf_clean = _WORKFLOW_SUFFIX_RE.sub("", _LEADING_NUM_RE.sub("", wf_dir.name))
        wf_title = _title_from_slug_name(wf_clean) or "Detail"
        caps: list[dict[str, Any]] = []
        route = f"/data/{slugify(wf_clean)}"
        for idx, jp in enumerate(step_jsons, start=1):
            rel = str(jp.relative_to(input_dir)).replace("\\", "/")
            seen_global_jsons.add(rel)
            if idx == 1:
                try:
                    raw = load_and_check_json_file(jp)
                    if isinstance(raw, dict):
                        r = normalize_route_path(_extract_raw_url(jp, raw))
                        if r and r != "/":
                            route = r
                except Exception:
                    pass
            step_lbl = _title_from_slug_name(jp.parent.name if jp.parent != wf_dir else jp.stem)
            shot_cand = next(
                (p for p in sorted(jp.parent.iterdir(), key=_natural_dir_key) if p.is_file() and p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")),
                None,
            )
            caps.append({
                "json_path": jp,
                "json_rel": rel,
                "screenshot_path": shot_cand,
                "type": "page_visit" if idx == 1 else "interaction",
                "interaction_type": "" if idx == 1 else "tab",
                "label": "" if idx == 1 else step_lbl,
                "sequence": 900000 + idx,
                "is_primary": idx == 1,
            })
        discovered.append({
            "page_id": f"disk-wf::{wf_dir.name}",
            "route": route,
            "title": wf_title,
            "raw_title": wf_title,
            "source_type": "app",
            "sequence": 900000,
            "captures": caps,
        })
    return discovered


def _build_site_graph_from_v2_navigation(
    input_dir: Path,
    nav_data: dict[str, Any],
    portal_structure: dict[str, Any] | None = None,
    portal: str | None = None,
) -> tuple[list[PlannedDoc], dict[str, str]]:
    """Build a clean site graph directly from schemaVersion 2.0 `navigation-flow.json`.

    Supports both unauthenticated public portals (flat top-level sections, no Dashboard wrapper)
    and authenticated portals (`client` / `admin`: Home -> Getting Started -> Dashboard -> Menus -> Profile),
    preserving all Admin quality protections (modal overlay stripping, dropdown pruning, zero `(2)` dupes,
    multi-capture workflow folders, and record-detail nesting).
    """
    effective_portal = (portal or str(nav_data.get("portal") or "")).strip().lower()
    is_public_portal = effective_portal in ("public", "govcon360")
    is_client_portal = effective_portal == "client"
    workspace_slug = "explore" if is_client_portal else "dashboard"
    workspace_label = "Explore" if is_client_portal else "Dashboard"
    _BOGUS_MENU_SLUGS = frozenset({"login", "sign-in", "view-all", "skip-to-main-content", "solitation-modified"})
    menus = [
        m for m in ((portal_structure or {}).get("menus") or [])
        if isinstance(m, dict) and slugify(str(m.get("slug") or m.get("label") or "")) not in _BOGUS_MENU_SLUGS
    ]
    obs_links, _ = collect_observed_dom_nav(input_dir)
    dom_route_order: dict[str, int] = {
        normalize_route_path(item["route"]): idx
        for idx, item in enumerate(obs_links, start=1)
        if item.get("route")
    }

    pages_raw = [p for p in (nav_data.get("pages") or []) if isinstance(p, dict)]
    history_raw = [h for h in (nav_data.get("history") or []) if isinstance(h, dict)]
    relationships = [r for r in (nav_data.get("relationships") or []) if isinstance(r, dict)]
    record_relationships = [r for r in (nav_data.get("recordRelationships") or []) if isinstance(r, dict)]

    page_by_id: dict[str, dict[str, Any]] = {
        str(p["pageId"]): p for p in pages_raw if p.get("pageId")
    }

    # Index history sequence, parentPageId, and capture metadata
    first_seq_by_page: dict[str, int] = {}
    parent_from_history: dict[str, str] = {}
    history_by_capture: dict[str, dict[str, Any]] = {}
    history_interactions_by_page: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for idx_h, ev in enumerate(history_raw, start=1):
        pid = str(ev.get("pageId") or "").strip()
        seq = int(ev.get("sequence") if ev.get("sequence") is not None else idx_h)
        if pid:
            first_seq_by_page[pid] = min(first_seq_by_page.get(pid, 999999), seq)
        ev_type = str(ev.get("type") or "").strip().lower()
        if ev_type == "page_visit" and ev.get("parentPageId") and pid:
            parent_from_history.setdefault(pid, str(ev["parentPageId"]).strip())
        cap_rel = str(ev.get("capture") or "").replace("\\", "/").strip()
        if cap_rel:
            history_by_capture.setdefault(cap_rel, {
                "sequence": seq,
                "type": ev_type,
                "interactionType": str(ev.get("interactionType") or "").strip().lower(),
                "label": str(ev.get("label") or "").strip(),
                "pageId": pid,
            })
        if ev_type == "interaction" and pid and cap_rel:
            history_interactions_by_page[pid].append({
                "type": "interaction",
                "interactionType": str(ev.get("interactionType") or "").strip().lower(),
                "label": str(ev.get("label") or "").strip(),
                "jsonPath": cap_rel,
                "screenshotPath": "",
                "sequence": seq,
            })

    # Structural menu parent map from relationships[]
    # Only unvisited dropdown/menu container nodes (e.g. /solutions-for, /features) act as structural parents;
    # visited content pages emit navbar links to every other page and must never overwrite menu parents.
    menu_parent_by_page: dict[str, str] = {}
    for rel in relationships:
        src_id, dst_id = _edge_endpoints(rel)
        if not src_id or not dst_id or src_id == dst_id:
            continue
        src_p = page_by_id.get(src_id)
        if not src_p or src_p.get("visited"):
            continue
        src_route = normalize_route_path(str(src_p.get("url") or ""))
        if src_route in ("/", "/home"):
            continue
        action_type = str(rel.get("actionType") or "").strip().lower()
        if action_type == "menu-navigation" or dst_id not in menu_parent_by_page:
            menu_parent_by_page[dst_id] = src_id

    # Data-detail parent map from recordRelationships[] (isRecordDetail: true)
    record_detail_parent: dict[str, str] = {}
    for rrel in record_relationships:
        src_id, dst_id = _edge_endpoints(rrel)
        if src_id and dst_id and src_id != dst_id:
            record_detail_parent.setdefault(dst_id, src_id)

    # Filter visited pages with existing capture JSONs on disk, deduplicating `/` and `/home`
    visited_pages: list[dict[str, Any]] = []
    seen_home_page: dict[str, Any] | None = None
    seen_global_jsons: set[str] = set()

    ordered_raw_pages = sorted(
        pages_raw,
        key=lambda p: (first_seq_by_page.get(str(p.get("pageId") or ""), 999999), str(p.get("url") or "")),
    )

    for p in ordered_raw_pages:
        if not p.get("visited"):
            continue
        pid = str(p.get("pageId") or "").strip()
        raw_url = str(p.get("url") or "")
        if not raw_url or _is_admin_or_edit_url(raw_url):
            continue
        route = normalize_route_path(raw_url)
        raw_title = str(p.get("title") or p.get("discoveryLabel") or "")
        base_title = _clean_nav_label(raw_title, "")
        if not base_title:
            base_title = _title_from_slug_name(route.split("/")[-1]) or "Overview"
        if _is_poison_page(base_title, route, raw_title):
            continue

        # Collect deduplicated captures for this page
        raw_caps: list[dict[str, Any]] = []
        seen_local_paths: set[str] = set()

        def _add_cap(
            json_rel: str,
            *,
            cap_type: str = "",
            interaction_type: str = "",
            label: str = "",
            shot_rel: str = "",
            fallback_order: int = 999999,
        ) -> None:
            norm_rel = json_rel.replace("\\", "/").strip()
            if not norm_rel or norm_rel in seen_local_paths or norm_rel in seen_global_jsons:
                return
            jp = input_dir / Path(norm_rel)
            if not jp.is_file():
                return
            h_meta = history_by_capture.get(norm_rel) or {}
            eff_itype = (interaction_type or h_meta.get("interactionType") or "").strip().lower()
            eff_type = (cap_type or h_meta.get("type") or ("interaction" if eff_itype else "page_visit")).strip().lower()
            eff_label = (label or h_meta.get("label") or "").strip()
            eff_seq = int(h_meta.get("sequence") if h_meta.get("sequence") is not None else fallback_order)
            shot_path: Path | None = None
            if shot_rel:
                cand_shot = input_dir / Path(shot_rel.replace("\\", "/").strip())
                if cand_shot.is_file():
                    shot_path = cand_shot
            seen_local_paths.add(norm_rel)
            seen_global_jsons.add(norm_rel)
            raw_caps.append({
                "json_path": jp,
                "json_rel": norm_rel,
                "screenshot_path": shot_path,
                "type": eff_type,
                "interaction_type": eff_itype,
                "label": eff_label,
                "sequence": eff_seq,
                "is_primary": eff_type != "interaction" and not eff_itype,
            })

        for c_idx, cap in enumerate(p.get("captures") or [], start=1):
            if not isinstance(cap, dict):
                continue
            _add_cap(
                str(cap.get("jsonPath") or cap.get("capture") or ""),
                cap_type=str(cap.get("type") or ""),
                interaction_type=str(cap.get("interactionType") or ""),
                label=str(cap.get("label") or ""),
                shot_rel=str(cap.get("screenshotPath") or ""),
                fallback_order=c_idx * 10,
            )

        if p.get("capture"):
            _add_cap(str(p["capture"]), cap_type="page_visit", fallback_order=0)

        for h_cap in history_interactions_by_page.get(pid) or []:
            _add_cap(
                h_cap["jsonPath"],
                cap_type="interaction",
                interaction_type=h_cap["interactionType"],
                label=h_cap["label"],
                shot_rel=h_cap.get("screenshotPath") or "",
                fallback_order=h_cap["sequence"],
            )

        if not raw_caps:
            continue

        # Sort captures: primary page_visit first, then interactions in sequence order
        raw_caps.sort(key=lambda c: (0 if c["is_primary"] else 1, c["sequence"], _natural_dir_key(c["json_path"])))

        # Deduplicate `/` and `/home` into a single Home entry (prevents Home + Home (2))
        if route in ("/", "/home"):
            if seen_home_page is not None:
                # Merge any extra non-primary interaction captures (e.g. dropdowns) into the single Home entry
                for c in raw_caps:
                    if not c["is_primary"]:
                        seen_home_page["captures"].append(c)
                continue
            home_entry = {
                "page_id": pid,
                "route": route,
                "title": "Home",
                "raw_title": raw_title,
                "source_type": str(p.get("sourceType") or "app").lower(),
                "sequence": first_seq_by_page.get(pid, 1),
                "captures": raw_caps,
            }
            seen_home_page = home_entry
            visited_pages.append(home_entry)
            continue

        # Detect record-detail workflows also via folder naming if recordRelationships omitted an edge
        if pid not in record_detail_parent:
            if any("detail-workflow" in c["json_rel"].lower() for c in raw_caps):
                hp = parent_from_history.get(pid)
                if hp and hp in page_by_id and page_by_id[hp].get("visited"):
                    record_detail_parent[pid] = hp

        visited_pages.append({
            "page_id": pid,
            "route": route,
            "raw_url": raw_url,
            "title": base_title,
            "raw_title": raw_title,
            "source_type": str(p.get("sourceType") or "app").lower(),
            "sequence": first_seq_by_page.get(pid, 999999),
            "captures": raw_caps,
        })

    # Safety net: pick up any `pages/*-detail-workflow/` on disk omitted or marked unvisited in navigation-flow.json
    disk_detail_pages = _discover_disk_detail_workflows(input_dir, seen_global_jsons)
    if disk_detail_pages:
        visited_pages.extend(disk_detail_pages)

    visited_by_id = {vp["page_id"]: vp for vp in visited_pages}

    # Re-bind every detail workflow deterministically by entity stem FIRST (prevents Agency Detail under Awards
    # and guarantees Contract Detail nests under Contracts even when recordRelationships is missing or cross-linked)
    detail_candidate_ids: set[str] = set(record_detail_parent.keys())
    for vp in visited_pages:
        if _extract_detail_entity_stem(vp):
            detail_candidate_ids.add(vp["page_id"])
    for did in detail_candidate_ids:
        dvp = visited_by_id.get(did)
        if not dvp:
            continue
        stem_parent = _match_detail_workflow_parent_by_stem(dvp, visited_pages, detail_candidate_ids)
        if stem_parent:
            record_detail_parent[did] = stem_parent

    # Deduplicate multiple sample detail records of the same entity type (e.g. 2 Vehicle or 2 Solicitation records):
    # keep the richest capture (most steps, then earliest sequence) to prevent `Vehicle` + `vehicle/vehicle-overview` dupes.
    detail_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for did, parent_id in list(record_detail_parent.items()):
        dvp = visited_by_id.get(did)
        if not dvp or parent_id not in visited_by_id:
            continue
        if normalize_route_path(dvp["route"]).startswith("/w/"):
            continue
        stem = _extract_detail_entity_stem(dvp) or slugify(dvp.get("title") or "")
        if stem:
            detail_groups[(parent_id, stem)].append(dvp)

    duplicate_detail_ids: set[str] = set()
    for _grp_key, members in detail_groups.items():
        if len(members) <= 1:
            continue
        members.sort(key=lambda m: (-len(m.get("captures") or []), m.get("sequence", 999999)))
        for redundant in members[1:]:
            duplicate_detail_ids.add(redundant["page_id"])
            record_detail_parent.pop(redundant["page_id"], None)

    if duplicate_detail_ids:
        visited_pages = [vp for vp in visited_pages if vp["page_id"] not in duplicate_detail_ids]
        visited_by_id = {vp["page_id"]: vp for vp in visited_pages}

    # On public portal, nest `/w/*` blog articles under `Resources > Blogs/` (matching the live portal's Blogs page)
    if is_public_portal:
        blogs_pid: str | None = None
        for vp in visited_pages:
            if normalize_route_path(vp["route"]) in ("/resources/blogs", "/blogs"):
                blogs_pid = vp["page_id"]
                break
        if blogs_pid is not None:
            for vp in visited_pages:
                if vp["page_id"] != blogs_pid and normalize_route_path(vp["route"]).startswith("/w/"):
                    record_detail_parent.setdefault(vp["page_id"], blogs_pid)

    # Client-portal structural cleanups (leaves Public & Admin untouched):
    if is_client_portal:
        # 1. Rehome User Management tabs captured under `/users?view=profile` into `/users` (Administration > User Management/)
        #    so `User Profile & Account Settings` keeps only `User Profile` and `Change Password`.
        users_admin_vp = next(
            (vp for vp in visited_pages if vp["route"] == "/users" and "view=profile" not in str(vp.get("raw_url") or "").lower()),
            None,
        )
        users_profile_vp = next(
            (vp for vp in visited_pages if "view=profile" in str(vp.get("raw_url") or "").lower()),
            None,
        )
        if users_admin_vp is not None and users_profile_vp is not None and len(users_profile_vp["captures"]) > 1:
            kept_profile_caps: list[dict[str, Any]] = []
            for cap in users_profile_vp["captures"]:
                if cap["is_primary"]:
                    kept_profile_caps.append(cap)
                else:
                    lbl_low = (cap.get("label") or "").strip().lower()
                    # Skip redundant "User Management" tab if it duplicates `/users` primary overview
                    if lbl_low == "user management":
                        continue
                    users_admin_vp["captures"].append(cap)
            users_profile_vp["captures"] = kept_profile_caps or users_profile_vp["captures"][:1]

        # 2. Deduplicate `/teaming-partnerships` when `/my-partners` already captures the exact same tab set
        tp_vp = next((vp for vp in visited_pages if vp["route"] == "/teaming-partnerships"), None)
        mp_vp = next((vp for vp in visited_pages if vp["route"] == "/my-partners"), None)
        if tp_vp is not None and mp_vp is not None:
            tp_tabs = {slugify(c.get("label") or "") for c in tp_vp["captures"] if not c["is_primary"] and c.get("label")}
            mp_tabs = {slugify(c.get("label") or "") for c in mp_vp["captures"] if not c["is_primary"] and c.get("label")}
            if tp_tabs and tp_tabs.issubset(mp_tabs):
                visited_pages = [vp for vp in visited_pages if vp["page_id"] != tp_vp["page_id"]]
                visited_by_id = {vp["page_id"]: vp for vp in visited_pages}

    # Pages that have record-detail (or blog-article) children become parent folders holding overview + children
    parents_with_detail_children: set[str] = {
        parent_id for child_id, parent_id in record_detail_parent.items()
        if child_id in visited_by_id and parent_id in visited_by_id
    }

    # Resolve each visited page's top-level section / menu placement
    # page_placement[pid] = (trail, eff_cat_slug, eff_cat_label, parent_slug, parent_label, eff_sec_pos, is_home)
    page_base_section: dict[str, tuple[str, str, int]] = {}
    for vp in visited_pages:
        pid = vp["page_id"]
        route = vp["route"]
        title = vp["title"]
        if route in ("/", "/home"):
            page_base_section[pid] = ("", "Home", 1)
            continue
        if is_public_portal:
            if any(k in route for k in ("/sign-in", "/sign-up", "/signup", "/login", "/forgot-password", "/reset-password")):
                page_base_section[pid] = ("getting-started", "Getting Started", 2)
                continue
            mp_page = page_by_id.get(menu_parent_by_page.get(pid, ""))
            hist_p = page_by_id.get(parent_from_history.get(pid, ""))
            page_base_section[pid] = _public_top_section(route, title, mp_page, hist_p, menus)
        else:
            first_rel_low = vp["captures"][0]["json_rel"].lower()
            raw_url_low = str(vp.get("raw_url") or route).lower()
            in_forgot_dir = "forgot-password/" in first_rel_low or first_rel_low.startswith("forgot-password")
            is_login_dir = first_rel_low.startswith("login/") or "/openid-connect/auth" in raw_url_low
            is_auth = (
                in_forgot_dir
                or is_login_dir
                or any(k in route for k in ("/sign-in", "/sign-up", "/signup", "/login", "/forgot-password"))
            )
            is_reset = (not in_forgot_dir) and any(k in route for k in ("/reset-password", "/change-password"))
            is_profile = is_reset or "view=profile" in raw_url_low or any(
                k in route for k in ("/profile", "/account-settings", "/user-profile")
            )
            if is_auth:
                page_base_section[pid] = ("getting-started", "Getting Started", 2)
            elif is_profile:
                page_base_section[pid] = ("user-profile-account-settings", "User Profile & Account Settings", 90)
            else:
                matched = _match_menu_from_blueprint(
                    route=route,
                    label=title,
                    path_str=vp["captures"][0]["json_rel"],
                    menus=menus,
                )
                if matched is not None:
                    page_base_section[pid] = matched
                else:
                    mp_id = menu_parent_by_page.get(pid)
                    mp_p = page_by_id.get(mp_id) if mp_id else None
                    if mp_p:
                        mp_lbl = _clean_nav_label(str(mp_p.get("discoveryLabel") or mp_p.get("title") or ""), "General")
                        page_base_section[pid] = (slugify(mp_lbl), mp_lbl, 50)
                    else:
                        cat_slug, cat_lbl = infer_category(route, title, {})
                        if cat_slug == "dashboard":
                            cat_pos = 1
                        else:
                            cat_pos = CATEGORY_ORDER.get(cat_slug, (cat_lbl, 50))[1]
                        if cat_slug == "getting-started":
                            cat_lbl = "Getting Started"
                        page_base_section[pid] = (cat_slug, cat_lbl, cat_pos)

    planned: list[PlannedDoc] = []
    used_rel_paths: set[str] = set()
    used_titles_per_folder: dict[str, set[str]] = defaultdict(set)
    route_to_rel_path: dict[str, str] = {}
    pos_counter_per_folder: dict[str, int] = defaultdict(int)
    section_child_pos: dict[tuple[str, str], int] = {}
    section_child_counter: dict[str, int] = defaultdict(int)

    _CLIENT_ROUTE_ORDER: dict[str, int] = {
        "/dashboard": 1,
        # Market Intel
        "/data/awards": 1,
        "/data/solicitations": 2,
        "/data/contracts": 3,
        "/data/vehicles": 4,
        "/data/vendors": 5,
        "/data/agencies": 6,
        "/data/offices": 7,
        "/people": 8,
        # Lead Prospector (matches live portal dropdown: Lead Workspace -> Find & Nurture -> ...)
        "/lead-workspace": 1,
        "/find-and-nurture": 2,
        "/procurement-notices": 3,
        "/sam.gov-leads": 4,
        "/recompetes": 5,
        # Business Development (matches live portal dropdown: Opportunities -> Accounts -> Contacts)
        "/opportunities": 1,
        "/accounts": 2,
        "/contacts": 3,
        # Teaming Partnerships
        "/my-partners": 1,
        "/partner-finder": 2,
        "/deal-registrations": 3,
        # Proposals
        "/proposals-1": 1,
        "/proposals": 1,
        "/rfp-questionnaire": 2,
        # Contracts
        "/contracts": 1,
        "/ingest-contract": 2,
        "/data/clauses": 3,
        "/data/wage-determinations": 4,
        # Administration
        "/users": 1,
        "/company-information": 2,
        "/saved-filters": 3,
        "/notifications": 4,
        # Reference (matches live portal help/utility dropdown)
        "/contact-us": 1,
        "/glossary": 2,
        "/naics": 3,
        "/pscs": 4,
        "/sins": 5,
        "/sics": 6,
        "/portal-terminology": 7,
        "/downloads": 8,
    }

    # Order pages so parent list pages are emitted before their record-detail children,
    # matching the live portal navbar sequence consistently in both Sidebar and Welcome Sections.
    def _page_sort_key(vp: dict[str, Any]) -> tuple[int, int, int, int]:
        pid = vp["page_id"]
        is_detail = 1 if pid in record_detail_parent and record_detail_parent[pid] in visited_by_id else 0
        sec_pos = page_base_section.get(pid, ("general", "General", 50))[2]
        route_rank = _CLIENT_ROUTE_ORDER.get(vp["route"], 500) if is_client_portal else 500
        return (is_detail, sec_pos, route_rank, vp["sequence"])

    for vp in sorted(visited_pages, key=_page_sort_key):
        pid = vp["page_id"]
        route = vp["route"]
        base_title = vp["title"]
        caps = vp["captures"]

        # Separate top-level navbar dropdown captures (only from root/dashboard) from in-page feature dropdowns
        is_root_or_dash = route in ("/", "/home", "/dashboard")
        regular_caps: list[dict[str, Any]] = []
        rehomed_dropdowns: list[tuple[dict[str, Any], str, str, str, str, int]] = []
        for c in caps:
            c_label = c["label"]
            c_rel = c["json_rel"]
            is_dd = c["interaction_type"] == "dropdown" or _is_dropdown_capture(c_label, c_rel)
            if is_dd and not is_public_portal and is_root_or_dash:
                it_lbl = _title_from_slug_name(c_label or c["json_path"].stem) or _title_from_slug_name(c["json_path"].parent.name) or "Menu"
                matched_m = _match_menu_from_blueprint(route="", label=it_lbl, path_str=c_rel, menus=menus)
                if matched_m is not None:
                    m_slug, m_lbl, m_pos = matched_m
                else:
                    clean_m_lbl = re.sub(r"\s+dropdown$", "", it_lbl, flags=re.IGNORECASE).strip() or it_lbl
                    m_slug, m_lbl, m_pos = slugify(clean_m_lbl), clean_m_lbl, 80
                rehomed_dropdowns.append((c, it_lbl, slugify(it_lbl), m_slug, m_lbl, m_pos))
            else:
                regular_caps.append(c)

        # Home page: flattened directly at user-guide/home.mdx
        if route in ("/", "/home"):
            if regular_caps:
                home_cap = regular_caps[0]
                rel_path = "home.mdx"
                used_rel_paths.add(rel_path)
                used_titles_per_folder[""].add("home")
                route_to_rel_path["/"] = rel_path
                route_to_rel_path["/home"] = rel_path
                pos_counter_per_folder[""] += 1
                planned.append(
                    PlannedDoc(
                        json_path=home_cap["json_path"],
                        route="/",
                        title="Home",
                        category_slug="",
                        category_label="Home",
                        doc_slug="home",
                        rel_doc_path=rel_path,
                        parent_category_slug="",
                        parent_category_label="",
                        position=1,
                        section_position=1,
                        category_trail=[],
                        screenshot_path=home_cap["screenshot_path"],
                    )
                )
        else:
            # Determine folder trail & grouping
            is_detail_child = pid in record_detail_parent and record_detail_parent[pid] in visited_by_id
            detail_parent_vp = visited_by_id[record_detail_parent[pid]] if is_detail_child else None
            anchor_pid = detail_parent_vp["page_id"] if detail_parent_vp is not None else pid
            sec_slug, sec_label, sec_pos = page_base_section.get(anchor_pid, ("general", "General", 50))

            if is_public_portal:
                trail: list[tuple[str, str, int]] = [(sec_slug, sec_label, sec_pos)]
                eff_sec_pos = sec_pos
                base_dir = sec_slug
                base_dir_label = sec_label
            elif sec_slug in ("getting-started", "user-profile-account-settings"):
                first_rel_low = regular_caps[0]["json_rel"].lower() if regular_caps else ""
                in_forgot_dir = "forgot-password/" in first_rel_low or first_rel_low.startswith("forgot-password")
                if sec_slug == "getting-started" and in_forgot_dir:
                    trail = [
                        ("getting-started", "Getting Started", 2),
                        ("getting-started/forgot-password", "Forgot Password", 3),
                    ]
                    eff_sec_pos = 2
                    base_dir = "getting-started/forgot-password"
                    base_dir_label = "Forgot Password"
                else:
                    trail = [(sec_slug, sec_label, sec_pos)]
                    eff_sec_pos = sec_pos
                    base_dir = sec_slug
                    base_dir_label = sec_label
                    if sec_slug == "user-profile-account-settings" and "view=profile" in str(vp.get("raw_url") or "").lower():
                        base_title = "User Profile"
            else:
                eff_sec_pos = 3
                trail = [(workspace_slug, workspace_label, 3)]
                if sec_slug == "dashboard":
                    base_dir = workspace_slug
                    base_dir_label = workspace_label
                else:
                    base_dir = f"{workspace_slug}/{sec_slug}"
                    base_dir_label = sec_label
                    trail.append((base_dir, sec_label, sec_pos))

            # Build folder nesting for multi-capture workflows, record-detail workflows, and blog articles
            if is_detail_child and detail_parent_vp is not None:
                p_label = detail_parent_vp["title"]
                p_slug = slugify(p_label)
                parent_entity_dir = f"{base_dir}/{p_slug}" if p_slug != base_dir.split("/")[-1] else base_dir
                if parent_entity_dir != base_dir:
                    p_order = section_child_pos.get((base_dir, parent_entity_dir), dom_route_order.get(detail_parent_vp["route"], 50))
                    trail.append((parent_entity_dir, p_label, p_order))
                is_blog_article = normalize_route_path(route).startswith("/w/")
                if is_blog_article:
                    detail_lbl = base_title
                    eff_cat_slug = parent_entity_dir
                    eff_cat_label = p_label
                    parent_slug, parent_label = base_dir, base_dir_label
                else:
                    detail_lbl = _v2_detail_group_label(base_title, regular_caps[0]["json_path"], p_label)
                    detail_slug = slugify(detail_lbl)
                    if len(regular_caps) > 1:
                        eff_cat_slug = f"{parent_entity_dir}/{detail_slug}"
                        eff_cat_label = detail_lbl
                        parent_slug, parent_label = parent_entity_dir, p_label
                        trail.append((eff_cat_slug, eff_cat_label, 50))
                    else:
                        eff_cat_slug = parent_entity_dir
                        eff_cat_label = p_label
                        parent_slug, parent_label = base_dir, base_dir_label
                group_title_for_cleaning = detail_lbl
            else:
                ent_slug = slugify(base_title)
                needs_entity_folder = (
                    (len(regular_caps) > 1 or pid in parents_with_detail_children)
                    and ent_slug != base_dir.split("/")[-1]
                )
                if needs_entity_folder:
                    eff_cat_slug = f"{base_dir}/{ent_slug}"
                    eff_cat_label = base_title
                    parent_slug, parent_label = base_dir, base_dir_label
                    if (base_dir, eff_cat_slug) not in section_child_pos:
                        section_child_counter[base_dir] += 1
                        section_child_pos[(base_dir, eff_cat_slug)] = section_child_counter[base_dir]
                    ent_pos = section_child_pos[(base_dir, eff_cat_slug)]
                    trail.append((eff_cat_slug, eff_cat_label, ent_pos))
                else:
                    eff_cat_slug = base_dir
                    eff_cat_label = base_dir_label
                    parent_slug = trail[-2][0] if len(trail) >= 2 else ""
                    parent_label = trail[-2][1] if len(trail) >= 2 else ""
                group_title_for_cleaning = base_title

            # Emit one PlannedDoc per capture in regular_caps
            for cap_idx, cap in enumerate(regular_caps):
                jp: Path = cap["json_path"]
                c_label = cap["label"]
                c_itype = cap["interaction_type"]
                is_modal = (c_itype == "modal") or _is_modal_capture(c_label, cap["json_rel"])

                if len(regular_caps) == 1:
                    if is_detail_child:
                        final_title = group_title_for_cleaning
                    elif base_dir == "getting-started/forgot-password":
                        final_title = _title_from_slug_name(jp.parent.name) or _clean_nav_label(base_title, "Step")
                    elif sec_slug == "getting-started" and (
                        base_title.lower().startswith("sign in to ")
                        or "login/" in cap["json_rel"].lower()
                    ):
                        final_title = "Sign In"
                    elif sec_slug == "user-profile-account-settings" and base_title.lower() == "reset password":
                        final_title = "Change Password"
                    else:
                        final_title = base_title
                else:
                    # Multi-capture workflow (e.g. People -> Agency, Vendors; Clause Library -> Add Filter, Filter, Keyword Filter)
                    if cap["is_primary"]:
                        final_title = f"{group_title_for_cleaning} Overview"
                    else:
                        raw_step = c_label or _title_from_slug_name(jp.stem) or _title_from_slug_name(jp.parent.name) or f"Step {cap_idx + 1}"
                        raw_step = _clean_nav_label(raw_step, f"Step {cap_idx + 1}")
                        final_title = _clean_subtab_title(raw_step, group_title_for_cleaning)
                        if (
                            is_detail_child
                            and detail_parent_vp is not None
                            and final_title.lower() != f"{group_title_for_cleaning} overview".lower()
                        ):
                            final_title = _strip_parent_prefix(final_title, detail_parent_vp["title"])

                doc_slug = slugify(final_title)
                folder_titles = used_titles_per_folder[eff_cat_slug]
                if final_title.lower() in folder_titles:
                    if final_title.endswith("Overview"):
                        continue
                    n = 2
                    while f"{final_title} ({n})".lower() in folder_titles:
                        n += 1
                    final_title = f"{final_title} ({n})"
                folder_titles.add(final_title.lower())

                rel_path = f"{eff_cat_slug}/{doc_slug}.mdx" if eff_cat_slug else f"{doc_slug}.mdx"
                if rel_path in used_rel_paths:
                    cand = doc_slug
                    n = 2
                    while (f"{eff_cat_slug}/{cand}.mdx" if eff_cat_slug else f"{cand}.mdx") in used_rel_paths:
                        cand = f"{doc_slug}-{n}"
                        n += 1
                    doc_slug = cand
                    rel_path = f"{eff_cat_slug}/{doc_slug}.mdx" if eff_cat_slug else f"{doc_slug}.mdx"

                used_rel_paths.add(rel_path)
                route_to_rel_path.setdefault(route, rel_path)
                if eff_cat_slug == base_dir:
                    section_child_counter[base_dir] += 1
                    doc_pos = section_child_counter[base_dir]
                else:
                    pos_counter_per_folder[eff_cat_slug] += 1
                    doc_pos = pos_counter_per_folder[eff_cat_slug]
                planned.append(
                    PlannedDoc(
                        json_path=jp,
                        route=route,
                        title=final_title,
                        category_slug=eff_cat_slug,
                        category_label=eff_cat_label,
                        doc_slug=doc_slug,
                        rel_doc_path=rel_path,
                        parent_category_slug=parent_slug,
                        parent_category_label=parent_label,
                        position=doc_pos,
                        section_position=eff_sec_pos,
                        category_trail=list(trail),
                        is_modal_overlay=is_modal,
                        screenshot_path=cap["screenshot_path"],
                    )
                )

        # Rehome authenticated dashboard dropdown-only captures (same smart pruning as v1)
        for cap, r_title, r_slug, m_slug, m_lbl, m_pos in rehomed_dropdowns:
            menu_dir = f"{workspace_slug}/{m_slug}"
            r_trail = [(workspace_slug, workspace_label, 3), (menu_dir, m_lbl, m_pos)]
            r_folder_titles = used_titles_per_folder[menu_dir]
            if r_title.lower() in r_folder_titles:
                n = 2
                while f"{r_title} ({n})".lower() in r_folder_titles:
                    n += 1
                r_title = f"{r_title} ({n})"
            r_folder_titles.add(r_title.lower())

            r_rel = f"{menu_dir}/{r_slug}.mdx"
            if r_rel in used_rel_paths:
                cand = r_slug
                n = 2
                while f"{menu_dir}/{cand}.mdx" in used_rel_paths:
                    cand = f"{r_slug}-{n}"
                    n += 1
                r_slug = cand
                r_rel = f"{menu_dir}/{r_slug}.mdx"

            used_rel_paths.add(r_rel)
            pos_counter_per_folder[menu_dir] += 1
            planned.append(
                PlannedDoc(
                    json_path=cap["json_path"],
                    route=f"/{m_slug}",
                    title=r_title,
                    category_slug=menu_dir,
                    category_label=m_lbl,
                    doc_slug=r_slug,
                    rel_doc_path=r_rel,
                    parent_category_slug=workspace_slug,
                    parent_category_label=workspace_label,
                    position=pos_counter_per_folder[menu_dir],
                    section_position=3,
                    category_trail=r_trail,
                    is_dropdown_only=True,
                    screenshot_path=cap["screenshot_path"],
                )
            )

    # Smart Dropdown Pruning for authenticated portals (keep dropdown captures only in empty menus)
    menus_with_real_pages: set[str] = set()
    for d in planned:
        if not d.is_dropdown_only and d.category_slug.startswith(f"{workspace_slug}/"):
            parts = d.category_slug.split("/")
            if len(parts) >= 2:
                menus_with_real_pages.add(f"{parts[0]}/{parts[1]}")

    filtered: list[PlannedDoc] = []
    for d in planned:
        if d.is_dropdown_only:
            parts = d.category_slug.split("/")
            menu_key = f"{parts[0]}/{parts[1]}" if len(parts) >= 2 else d.category_slug
            if menu_key in menus_with_real_pages:
                continue
        filtered.append(d)

    # Discover standalone `<portal>/forgot-password/` steps if present and not already included
    seen_jsons: set[Path] = set()
    for d in filtered:
        try:
            seen_jsons.add(d.json_path.resolve())
        except OSError:
            seen_jsons.add(d.json_path)

    fp_docs = _discover_forgot_password_docs(input_dir, seen_jsons, used_rel_paths, route_to_rel_path)
    if fp_docs:
        insert_at = 0
        for i, d in enumerate(filtered):
            if d.category_slug in ("", "getting-started"):
                insert_at = i + 1
        filtered[insert_at:insert_at] = fp_docs

    # Guarantee forgot-password steps are ALWAYS ordered by numbered capture folder (001 -> 002 -> 003 -> 004)
    fp_indices = [i for i, d in enumerate(filtered) if d.category_slug == "getting-started/forgot-password"]
    if fp_indices:
        fp_sorted = sorted(
            (filtered[i] for i in fp_indices),
            key=lambda d: _natural_dir_key(d.json_path.parent),
        )
        for pos, d in enumerate(fp_sorted, start=1):
            d.position = pos
        for idx_slot, d in zip(fp_indices, fp_sorted):
            filtered[idx_slot] = d

    return filtered, route_to_rel_path


def build_site_graph_from_navigation(
    input_dir: Path,
    portal_structure: dict[str, Any] | None = None,
    portal: str | None = None,
) -> tuple[list[PlannedDoc], dict[str, str]] | None:
    """Build a zero-hardcoding hybrid site graph:
      - If v1 `navigation/documentation-structure.json` exists, runs the proven v1 builder untouched.
      - Otherwise, if v2.0 `navigation/navigation-flow.json` exists, runs the v2.0 builder.
    """
    nav_dir = input_dir / "navigation"
    doc_struct_path = nav_dir / "documentation-structure.json"
    if not doc_struct_path.is_file():
        nav_v2 = _load_v2_navigation_flow(input_dir)
        if nav_v2 is not None:
            return _build_site_graph_from_v2_navigation(
                input_dir, nav_v2, portal_structure=portal_structure, portal=portal
            )
        return None

    doc_struct = load_and_check_json_file(doc_struct_path)
    if not isinstance(doc_struct, dict) or not isinstance(doc_struct.get("sections"), list):
        nav_v2 = _load_v2_navigation_flow(input_dir)
        if nav_v2 is not None:
            return _build_site_graph_from_v2_navigation(
                input_dir, nav_v2, portal_structure=portal_structure, portal=portal
            )
        return None

    menus = list((portal_structure or {}).get("menus") or [])
    obs_links, _ = collect_observed_dom_nav(input_dir)
    dom_route_order: dict[str, int] = {
        normalize_route_path(item["route"]): idx
        for idx, item in enumerate(obs_links, start=1)
        if item.get("route")
    }

    # Optional crawling-history.json for true visit sequence
    visit_seq: dict[str, int] = {}
    history_path = nav_dir / "crawling-history.json"
    if history_path.is_file():
        try:
            hist = load_and_check_json_file(history_path)
            for ev in (hist.get("events") or []) if isinstance(hist, dict) else []:
                if isinstance(ev, dict) and ev.get("pageId") and ev.get("sequence") is not None:
                    visit_seq.setdefault(str(ev["pageId"]), int(ev["sequence"]))
        except Exception:
            pass

    planned: list[PlannedDoc] = []
    used_rel_paths: set[str] = set()
    used_titles_per_folder: dict[str, set[str]] = defaultdict(set)
    route_to_rel_path: dict[str, str] = {}
    pos_counter_per_folder: dict[str, int] = defaultdict(int)

    sections = sorted(
        (s for s in doc_struct["sections"] if isinstance(s, dict)),
        key=lambda s: int(s.get("guideOrder", 999)),
    )

    for sec_idx, sec in enumerate(sections, start=1):
        raw_sec_name = _clean_nav_label(str(sec.get("name") or f"Section {sec_idx}"), f"Section {sec_idx}")
        raw_sec_slug = slugify(raw_sec_name)

        # Normalize universal onboarding section names
        is_home_sec = raw_sec_slug in ("website-landing-page", "landing-page", "home")
        is_auth_sec = raw_sec_slug in ("authentication", "auth", "getting-started")
        is_profile_sec = any(k in raw_sec_slug for k in ("user-profile", "account-settings", "profile"))

        subsections = sorted(
            (ss for ss in (sec.get("subsections") or []) if isinstance(ss, dict)),
            key=lambda ss: int(ss.get("guideOrder", 999)),
        )

        for sub in subsections:
            raw_sub_name = sub.get("name")
            sub_label = _clean_nav_label(str(raw_sub_name), "") if raw_sub_name else ""
            sub_slug = slugify(sub_label) if sub_label else ""

            pages = list(p for p in (sub.get("pages") or []) if isinstance(p, dict))
            if is_home_sec or is_auth_sec:
                pages.sort(
                    key=lambda p: _auth_sort_rank(
                        _clean_nav_label(str(p.get("pageName") or "")),
                        normalize_route_path(str(p.get("url") or "")),
                        visit_seq.get(str(p.get("pageId") or ""), int(p.get("guideOrder", 999))),
                    )
                )
            else:
                pages.sort(key=lambda p: (int(p.get("guideOrder", 999)), visit_seq.get(str(p.get("pageId") or ""), 999)))

            page_title_counts: Counter[str] = Counter(
                _clean_nav_label(str(p.get("pageName") or "")).lower() for p in pages
            )

            for page in pages:
                route = normalize_route_path(str(page.get("url") or ""))
                raw_page_name = str(page.get("pageName") or "")
                base_title = _clean_nav_label(raw_page_name, "Overview")
                if _is_poison_page(base_title, route, raw_page_name):
                    continue
                if route in ("/", "/home") and (is_home_sec or is_auth_sec):
                    base_title = "Homepage"
                elif base_title.lower().startswith("sign in to "):
                    base_title = "Sign In"

                json_files = [str(j) for j in (page.get("jsonFiles") or []) if isinstance(j, str)]
                interactions = [it for it in (page.get("interactions") or []) if isinstance(it, dict)]
                interaction_paths = {str(it.get("jsonPath") or "").replace("\\", "/") for it in interactions}

                entries: list[tuple[Path, str, str]] = []
                primary_jsons = [j for j in json_files if j.replace("\\", "/") not in interaction_paths]

                if primary_jsons and interactions:
                    first_int_label = slugify(str(interactions[0].get("label") or ""))
                    if any(first_int_label and first_int_label in pj.lower() for pj in primary_jsons):
                        primary_jsons = []

                for pj in primary_jsons[:1]:
                    jp = input_dir / Path(pj)
                    if not jp.is_file():
                        continue
                    file_lbl = _title_from_slug_name(jp.stem) or _title_from_slug_name(jp.parent.name)
                    if page_title_counts[base_title.lower()] > 1 and file_lbl:
                        lbl = _clean_subtab_title(file_lbl, base_title)
                    elif interactions and file_lbl and file_lbl.lower() != base_title.lower():
                        # Preserve descriptive stem like "Accounts Home" instead of repeating folder name "Accounts"
                        lbl = file_lbl
                    else:
                        lbl = base_title
                    entries.append((jp, lbl, slugify(lbl)))

                rehomed_dropdowns: list[tuple[Path, str, str, str, str, int]] = []
                modal_json_paths: set[Path] = set()
                for it in interactions:
                    ij = str(it.get("jsonPath") or "")
                    raw_it_lbl = str(it.get("label") or "")
                    if not ij:
                        continue
                    jp = input_dir / Path(ij)
                    if not jp.is_file():
                        continue
                    folder_lbl = _title_from_slug_name(jp.parent.name)
                    it_lbl = _title_from_slug_name(raw_it_lbl or jp.stem) or folder_lbl or _title_from_slug_name(jp.stem) or "Step"
                    if _is_dropdown_capture(raw_it_lbl, ij):
                        matched_menu = _match_menu_from_blueprint(route="", label=it_lbl, path_str=ij, menus=menus)
                        if matched_menu is not None:
                            m_slug, m_lbl, m_pos = matched_menu
                            rehomed_dropdowns.append((jp, it_lbl, slugify(it_lbl), m_slug, m_lbl, m_pos))
                            continue
                        # Even without a Vision match, route dropdown capture to its own clean menu folder under Dashboard
                        clean_menu_lbl = re.sub(r"\s+dropdown$", "", it_lbl, flags=re.IGNORECASE).strip() or it_lbl
                        rehomed_dropdowns.append((jp, it_lbl, slugify(it_lbl), slugify(clean_menu_lbl), clean_menu_lbl, 80))
                        continue
                    # Prefer concise numbered folder name (e.g. 012-upload-invoice -> Upload Invoice) over verbose parent-prefixed label
                    concise_lbl = folder_lbl if folder_lbl and len(folder_lbl) < len(it_lbl) else it_lbl
                    concise_lbl = _clean_subtab_title(concise_lbl, base_title)
                    if sub_label:
                        concise_lbl = _strip_parent_prefix(concise_lbl, sub_label)
                    if _is_modal_capture(raw_it_lbl, ij) or _is_modal_capture(concise_lbl, str(jp)):
                        modal_json_paths.add(jp)
                    entries.append((jp, concise_lbl, slugify(concise_lbl)))

                if not entries and not rehomed_dropdowns:
                    continue

                # Determine folder hierarchy & category trail
                trail: list[tuple[str, str, int]] = []
                if is_home_sec:
                    # Flatten single homepage directly at user-guide root as `Home` (no `Home > Homepage` wrapper)
                    eff_cat_slug = ""
                    eff_cat_label = "Home"
                    parent_slug, parent_label, eff_sec_pos = "", "", 1
                    trail = []
                    entries = [(jp, "Home", "home") for jp, _t, _s in entries[:1]]
                elif is_auth_sec:
                    # Route authenticated Reset/Change Password under User Profile & Account Settings;
                    # keep Sign Up, Login, and Forgot Password under Getting Started
                    in_forgot_dir = any(
                        "forgot-password" in str(jp).replace("\\", "/").lower()
                        for jp, _, _ in entries
                    )
                    is_reset_pw = (not in_forgot_dir) and (
                        any(k in route.lower() for k in ("/reset-password", "/change-password"))
                        or any(k in base_title.lower() for k in ("reset password", "change password"))
                    )
                    if is_reset_pw:
                        eff_cat_slug = "user-profile-account-settings"
                        eff_cat_label = "User Profile & Account Settings"
                        parent_slug, parent_label, eff_sec_pos = "", "", 90
                        trail = [("user-profile-account-settings", "User Profile & Account Settings", 90)]
                        # Match the actual in-portal UI heading & user profile menu label ("Change Password")
                        entries = [
                            (jp, "Change Password", "change-password")
                            if lbl.strip().lower() == "reset password"
                            else (jp, lbl, sl)
                            for jp, lbl, sl in entries
                        ]
                    elif in_forgot_dir:
                        eff_cat_slug = "getting-started/forgot-password"
                        eff_cat_label = "Forgot Password"
                        parent_slug, parent_label, eff_sec_pos = "getting-started", "Getting Started", 2
                        trail = [
                            ("getting-started", "Getting Started", 2),
                            ("getting-started/forgot-password", "Forgot Password", 3),
                        ]
                        # Normalize title from numbered folder (e.g. 003-reset-email -> Reset Email, never Reset Email.png)
                        clean_entries: list[tuple[Path, str, str]] = []
                        for jp, lbl, _sl in entries:
                            nice = _title_from_slug_name(jp.parent.name) or _clean_nav_label(lbl, "Step")
                            clean_entries.append((jp, nice, slugify(nice)))
                        entries = clean_entries
                    else:
                        eff_cat_slug = "getting-started"
                        eff_cat_label = "Getting Started"
                        parent_slug, parent_label, eff_sec_pos = "", "", 2
                        trail = [("getting-started", "Getting Started", 2)]
                elif is_profile_sec:
                    # Match the actual in-portal UI heading & user profile menu label ("Change Password")
                    entries = [
                        (jp, "Change Password", "change-password")
                        if lbl.strip().lower() == "reset password"
                        else (jp, lbl, sl)
                        for jp, lbl, sl in entries
                    ]
                    if base_title.strip().lower() == "reset password":
                        base_title = "Change Password"
                    parent_slug, parent_label, eff_sec_pos = raw_sec_slug, raw_sec_name, 90
                    if len(entries) > 1:
                        ent_slug = slugify(base_title)
                        eff_cat_slug = f"{raw_sec_slug}/{ent_slug}"
                        eff_cat_label = base_title
                        trail = [(raw_sec_slug, raw_sec_name, 90), (eff_cat_slug, eff_cat_label, 1)]
                    else:
                        eff_cat_slug = raw_sec_slug
                        eff_cat_label = raw_sec_name
                        parent_slug, parent_label = "", ""
                        trail = [(raw_sec_slug, raw_sec_name, 90)]
                else:
                    # Dynamic Workspace: everything sits inside Dashboard -> <Portal Menu> [-> <Entity>]
                    eff_sec_pos = 3
                    trail = [("dashboard", "Dashboard", 3)]
                    matched = _match_menu_from_blueprint(
                        route=route,
                        label=sub_label or base_title,
                        path_str=str(entries[0][0]) if entries else "",
                        menus=menus,
                    )
                    if matched is not None:
                        m_slug, m_lbl, m_pos = matched
                    elif sub_slug:
                        m_slug, m_lbl, m_pos = sub_slug, sub_label, 50
                    else:
                        m_slug, m_lbl, m_pos = "general", "General", 85

                    if m_slug == "dashboard":
                        menu_dir = "dashboard"
                    else:
                        menu_dir = f"dashboard/{m_slug}"
                        trail.append((menu_dir, m_lbl, m_pos))

                    # Nest multi-step/multi-tab entities inside their own subfolder unless entity == menu name
                    ent_slug = slugify(sub_label or base_title)
                    ent_label = sub_label or base_title
                    if (len(entries) > 1 or page_title_counts[base_title.lower()] > 1) and ent_slug != m_slug:
                        eff_cat_slug = f"{menu_dir}/{ent_slug}"
                        eff_cat_label = ent_label
                        parent_slug, parent_label = menu_dir, m_lbl
                        ent_pos = dom_route_order.get(route, 50)
                        trail.append((eff_cat_slug, eff_cat_label, ent_pos))
                    else:
                        eff_cat_slug = menu_dir
                        eff_cat_label = m_lbl
                        parent_slug, parent_label = "dashboard", "Dashboard"

                for jp, final_title, doc_slug in entries:
                    folder_titles = used_titles_per_folder[eff_cat_slug]
                    if final_title.lower() in folder_titles:
                        if final_title.endswith("Overview"):
                            continue
                        n = 2
                        while f"{final_title} ({n})".lower() in folder_titles:
                            n += 1
                        final_title = f"{final_title} ({n})"
                    folder_titles.add(final_title.lower())

                    rel_path = f"{eff_cat_slug}/{doc_slug}.mdx" if eff_cat_slug else f"{doc_slug}.mdx"
                    if rel_path in used_rel_paths:
                        cand = doc_slug
                        n = 2
                        while (f"{eff_cat_slug}/{cand}.mdx" if eff_cat_slug else f"{cand}.mdx") in used_rel_paths:
                            cand = f"{doc_slug}-{n}"
                            n += 1
                        doc_slug = cand
                        rel_path = f"{eff_cat_slug}/{doc_slug}.mdx" if eff_cat_slug else f"{doc_slug}.mdx"

                    used_rel_paths.add(rel_path)
                    route_to_rel_path.setdefault(route, rel_path)
                    pos_counter_per_folder[eff_cat_slug] += 1
                    planned.append(
                        PlannedDoc(
                            json_path=jp,
                            route=route,
                            title=final_title,
                            category_slug=eff_cat_slug,
                            category_label=eff_cat_label,
                            doc_slug=doc_slug,
                            rel_doc_path=rel_path,
                            parent_category_slug=parent_slug,
                            parent_category_label=parent_label,
                            position=pos_counter_per_folder[eff_cat_slug],
                            section_position=eff_sec_pos,
                            category_trail=list(trail),
                            is_modal_overlay=(jp in modal_json_paths) or _is_modal_capture(final_title, str(jp)),
                        )
                    )

                for r_jp, r_title, r_slug, m_slug, m_lbl, m_pos in rehomed_dropdowns:
                    menu_dir = f"dashboard/{m_slug}"
                    r_trail = [("dashboard", "Dashboard", 3), (menu_dir, m_lbl, m_pos)]
                    r_folder_titles = used_titles_per_folder[menu_dir]
                    if r_title.lower() in r_folder_titles:
                        n = 2
                        while f"{r_title} ({n})".lower() in r_folder_titles:
                            n += 1
                        r_title = f"{r_title} ({n})"
                    r_folder_titles.add(r_title.lower())

                    r_rel = f"{menu_dir}/{r_slug}.mdx"
                    if r_rel in used_rel_paths:
                        cand = r_slug
                        n = 2
                        while f"{menu_dir}/{cand}.mdx" in used_rel_paths:
                            cand = f"{r_slug}-{n}"
                            n += 1
                        r_slug = cand
                        r_rel = f"{menu_dir}/{r_slug}.mdx"

                    used_rel_paths.add(r_rel)
                    pos_counter_per_folder[menu_dir] += 1
                    planned.append(
                        PlannedDoc(
                            json_path=r_jp,
                            route=f"/{m_slug}",
                            title=r_title,
                            category_slug=menu_dir,
                            category_label=m_lbl,
                            doc_slug=r_slug,
                            rel_doc_path=r_rel,
                            parent_category_slug="dashboard",
                            parent_category_label="Dashboard",
                            position=pos_counter_per_folder[menu_dir],
                            section_position=3,
                            category_trail=r_trail,
                            is_dropdown_only=True,
                        )
                    )

    # Smart post-pass:
    # 1. Detect nested sub-dropdowns (e.g. `administration-user-administration-dropdown` -> `User Administration` under `Administration`)
    #    and nest matching sibling request/email pages cleanly inside `dashboard/<menu>/<sub-menu>/` if present.
    sub_dropdown_map: dict[str, tuple[str, str]] = {}  # parent_menu_dir -> (sub_slug, sub_label)
    for d in planned:
        if not d.is_dropdown_only:
            continue
        menu_slug = d.category_slug.split("/")[-1]
        clean_title = re.sub(r"\s+dropdown$", "", d.title, flags=re.IGNORECASE).strip()
        prefix = d.category_label.strip()
        if clean_title.lower().startswith(prefix.lower()) and len(clean_title) > len(prefix) + 1:
            sub_lbl = clean_title[len(prefix):].strip(" -–—")
            if sub_lbl:
                sub_dropdown_map[d.category_slug] = (slugify(sub_lbl), sub_lbl)

    if sub_dropdown_map:
        for d in planned:
            if d.is_dropdown_only:
                continue
            for parent_dir, (sub_slug, sub_lbl) in sub_dropdown_map.items():
                if d.category_slug.startswith(f"{parent_dir}/"):
                    # Keep sub_slug right under parent_dir (e.g. dashboard/administration/user-administration/...)
                    rest = d.category_slug[len(parent_dir):].lstrip("/")
                    if rest.startswith(f"{sub_slug}/") or rest == sub_slug:
                        continue
                    new_sub_dir = f"{parent_dir}/{sub_slug}"
                    new_cat = f"{new_sub_dir}/{rest}" if rest else new_sub_dir
                    old_rel = d.rel_doc_path
                    d.category_slug = new_cat
                    d.rel_doc_path = f"{new_cat}/{d.doc_slug}.mdx"
                    # Rebuild trail with the nested sub-dropdown folder inserted right after parent_dir
                    new_trail: list[tuple[str, str, int]] = []
                    inserted = False
                    for t_dir, t_lbl, t_pos in d.category_trail:
                        if t_dir == parent_dir:
                            new_trail.append((t_dir, t_lbl, t_pos))
                            new_trail.append((new_sub_dir, sub_lbl, 1))
                            inserted = True
                        elif inserted:
                            t_rest = t_dir[len(parent_dir):].lstrip("/")
                            new_trail.append((f"{new_sub_dir}/{t_rest}", t_lbl, t_pos))
                        else:
                            new_trail.append((t_dir, t_lbl, t_pos))
                    d.category_trail = new_trail
                    if d.route in route_to_rel_path and route_to_rel_path[d.route] == old_rel:
                        route_to_rel_path[d.route] = d.rel_doc_path

    # 2. Smart Dropdown Pruning: keep `*-dropdown` pages ONLY in menu folders that have NO real child pages
    #    (e.g., keep Data Management Dropdown & Marketing Management Dropdown; prune Commerce & Administration dropdowns).
    menus_with_real_pages: set[str] = set()
    for d in planned:
        if not d.is_dropdown_only and d.category_slug.startswith("dashboard/"):
            parts = d.category_slug.split("/")
            if len(parts) >= 2:
                menus_with_real_pages.add(f"{parts[0]}/{parts[1]}")

    filtered: list[PlannedDoc] = []
    for d in planned:
        if d.is_dropdown_only:
            parts = d.category_slug.split("/")
            menu_key = f"{parts[0]}/{parts[1]}" if len(parts) >= 2 else d.category_slug
            if menu_key in menus_with_real_pages:
                continue
        filtered.append(d)

    seen_jsons: set[Path] = set()
    for d in filtered:
        try:
            seen_jsons.add(d.json_path.resolve())
        except OSError:
            seen_jsons.add(d.json_path)

    fp_docs = _discover_forgot_password_docs(input_dir, seen_jsons, used_rel_paths, route_to_rel_path)
    if fp_docs:
        insert_at = 0
        for i, d in enumerate(filtered):
            if d.category_slug in ("", "getting-started"):
                insert_at = i + 1
        filtered[insert_at:insert_at] = fp_docs

    # Guarantee forgot-password steps are ALWAYS ordered by numbered capture folder (001 -> 002 -> 003 -> 004)
    fp_indices = [i for i, d in enumerate(filtered) if d.category_slug == "getting-started/forgot-password"]
    if fp_indices:
        fp_sorted = sorted(
            (filtered[i] for i in fp_indices),
            key=lambda d: _natural_dir_key(d.json_path.parent),
        )
        for pos, d in enumerate(fp_sorted, start=1):
            d.position = pos
        for idx_slot, d in zip(fp_indices, fp_sorted):
            filtered[idx_slot] = d

    return filtered, route_to_rel_path