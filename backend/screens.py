"""
The screen registry (Jarvis Stage 1): the one list of what the assistant may open.

Every screen, tab, record type and filter the assistant can put in front of Bandile is
declared here and nowhere else. The browser reads the same list (``GET /screens``), so the
two never disagree.

  open_screen(db, …)         the tool: a screen, optionally a tab, a record to focus and a
                             filter. Returns a UI directive (names and ids only, never
                             markup) or a plain refusal with what is allowed.
  validate_ui_state(db, raw) what the browser says is on screen, checked against this
                             registry and the database. Anything that does not check out
                             is dropped. It is a hint for resolving "this one"; it never
                             authorises anything.
  describe_ui_state(state)   the one line the model is given about it.

A screen of kind ``page`` is one of the app's real pages (the browser navigates to it). A
screen of kind ``stage`` is one of the report views ``show_view`` already opens; the tool
hands those to ``show_view`` so there is one way to ask for either.
"""

import re

from fastapi import APIRouter

import models
import business_common

router = APIRouter()

# key → title, kind, tabs (first is the default), filters (name → "text" | "bool" | "int")
SCREENS: dict[str, dict] = {
    "home":         {"title": "Command Centre", "kind": "page"},
    "business":     {"title": "Business", "kind": "page",
                     "tabs": ["pipeline", "clients", "portfolio", "brand"],
                     "filters": {"segment": "text", "show_closed": "bool", "show_paused": "bool",
                                 "stage": "text", "town": "text"}},
    "agents":       {"title": "Agents", "kind": "page"},
    "applications": {"title": "Applications", "kind": "page"},
    "budget":       {"title": "Budget", "kind": "page"},
    "syllabus":     {"title": "Syllabus", "kind": "page", "filters": {"subject": "text", "paper": "text"}},
    "history":      {"title": "Conversations", "kind": "page", "filters": {"q": "text"}},
    "annual":       {"title": "Annual Targets", "kind": "page"},
    "timetable":    {"title": "Timetable", "kind": "page"},
    "health":       {"title": "Health", "kind": "page"},
    "warroom":      {"title": "War Room", "kind": "page"},
    "settings":     {"title": "Settings", "kind": "page"},
    "guide":        {"title": "Design Guide", "kind": "page"},
    # Report views: opened on the stage by show_view.
    "brief":        {"title": "Today's Brief", "kind": "stage"},
    "deadlines":    {"title": "Deadlines", "kind": "stage", "filters": {"days": "int"}},
    "note":         {"title": "Note", "kind": "stage", "filters": {"title": "text"}},
    "changes":      {"title": "Recent changes", "kind": "stage", "filters": {"limit": "int"}},
    "progress":     {"title": "Progress", "kind": "stage"},
}

TAB_TITLES = {"pipeline": "Pipeline", "clients": "Clients", "portfolio": "Portfolio", "brand": "Brand"}

# What he might call a screen → (screen, tab).
ALIASES: dict[str, tuple[str, str | None]] = {
    "command_centre": ("home", None), "command_center": ("home", None), "dashboard": ("home", None),
    "crm": ("business", "clients"), "clients": ("business", "clients"), "client": ("business", "clients"),
    "customers": ("business", "clients"),
    "pipeline": ("business", "pipeline"), "leads": ("business", "pipeline"), "outreach": ("business", "pipeline"),
    "pipeline_today": ("business", "pipeline"), "follow_ups": ("business", "pipeline"),
    "sales": ("business", "pipeline"),
    "portfolio": ("business", "portfolio"), "projects": ("business", "portfolio"),
    "brand": ("business", "brand"), "content": ("business", "brand"),
    "money": ("budget", None), "finance": ("budget", None), "finances": ("budget", None),
    "ledger": ("budget", None), "buckets": ("budget", None),
    "academics": ("syllabus", None), "topics": ("syllabus", None),
    "conversations": ("history", None), "chat_history": ("history", None), "past_conversations": ("history", None),
    "targets": ("annual", None), "annual_targets": ("annual", None), "goals": ("annual", None),
    "war_room": ("warroom", None), "design_guide": ("guide", None),
    "integrations": ("settings", None), "notifications": ("settings", None), "models": ("settings", None),
    "todays_brief": ("brief", None), "today": ("brief", None),
    "exams": ("deadlines", None), "recent_changes": ("changes", None), "undo": ("changes", None),
    "notes": ("note", None), "agent": ("agents", None), "staff": ("agents", None),
    "application": ("applications", None),
}


def _lead_label(row):
    return [row.name, row.company, row.owner_name, row.handle]


def _client_label(row):
    return [row.name, row.company]


# type → the table it lives in, the page (and tab) that shows it, and how it is named.
# ``parent`` names the record whose detail must be open for this one to be visible.
RECORDS: dict[str, dict] = {
    "client":         {"model": "Client", "screen": "business", "tab": "clients", "label": _client_label},
    "lead":           {"model": "Lead", "screen": "business", "tab": "pipeline", "label": _lead_label},
    "deal":           {"model": "Deal", "screen": "business", "tab": "clients", "label": lambda r: r.title,
                       "parent": ("client", "client_id")},
    "payment":        {"model": "Payment", "screen": "business", "tab": "clients", "label": lambda r: r.title,
                       "parent": ("client", "client_id")},
    "project":        {"model": "Project", "screen": "business", "tab": "portfolio", "label": lambda r: r.title},
    "content_idea":   {"model": "ContentIdea", "screen": "business", "tab": "brand", "label": lambda r: r.title},
    "application":    {"model": "Application", "screen": "applications", "tab": None,
                       "label": lambda r: [r.name, r.institution]},
    "syllabus_point": {"model": "SyllabusPoint", "screen": "syllabus", "tab": None,
                       "label": lambda r: [r.title, f"{r.topic_code or ''} {r.title}"]},
    "transaction":    {"model": "LedgerTransaction", "screen": "budget", "tab": None,
                       "label": lambda r: r.note or r.category},
    "task":           {"model": "Todo", "screen": "home", "tab": None, "label": lambda r: r.text},
    "annual_target":  {"model": "AnnualTarget", "screen": "annual", "tab": None, "label": lambda r: r.name},
    "agent":          {"model": None, "screen": "agents", "tab": None, "label": None},
}
# When he gives a name and no type, these are tried, in this order.
_NAME_SEARCH = ("client", "lead", "project", "application", "deal", "content_idea", "agent")

_RECORD_ALIASES = {"customer": "client", "prospect": "lead", "idea": "content_idea", "todo": "task",
                   "topic": "syllabus_point", "target": "annual_target", "entry": "transaction"}


def _slug(text) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(text or "").strip().lower().replace("'", "")).strip("_")


def page_names() -> list[str]:
    return sorted(SCREENS)


def tables() -> dict:
    """table name → the record type, page and tab that show its rows (for live patching)."""
    out = {}
    for kind, spec in RECORDS.items():
        if spec["model"]:
            out[getattr(models, spec["model"]).__tablename__] = {
                "type": kind, "screen": spec["screen"], "tab": spec["tab"]}
    return out


def registry() -> dict:
    """The registry as the browser reads it."""
    return {
        "screens": {key: {"title": s["title"], "kind": s["kind"], "tabs": s.get("tabs", []),
                          "filters": sorted(s.get("filters", {}))} for key, s in SCREENS.items()},
        "records": {kind: {"screen": spec["screen"], "tab": spec["tab"],
                           "parent": spec["parent"][0] if spec.get("parent") else None}
                    for kind, spec in RECORDS.items()},
        "tables": tables(),
    }


@router.get("/screens")
def screens_endpoint():
    return registry()


# ── Resolving a screen ───────────────────────────────────────

def resolve_screen(name, tab=None) -> tuple[str | None, str | None, str | None]:
    """``(screen, tab, error)``. A tab name given as the screen ("clients") is understood."""
    key = _slug(name)
    alias_tab = None
    if key not in SCREENS:
        if key in ALIASES:
            key, alias_tab = ALIASES[key]
        else:
            return None, None, f"unknown screen '{name}'. Allowed: {', '.join(page_names())}"
    tabs = SCREENS[key].get("tabs") or []
    chosen = _slug(tab) if tab else alias_tab
    if chosen and chosen not in tabs:
        aliased = ALIASES.get(chosen)
        if aliased and aliased[0] == key and aliased[1] in tabs:
            chosen = aliased[1]
        elif tabs:
            return None, None, f"unknown tab '{tab}' on {SCREENS[key]['title']}. Allowed: {', '.join(tabs)}"
        else:
            chosen = None
    return key, (chosen or (tabs[0] if tabs else None)), None


def title_of(screen: str, tab: str | None = None) -> str:
    title = SCREENS[screen]["title"]
    return f"{title} › {TAB_TITLES.get(tab, tab.title())}" if tab else title


# ── Resolving a record ───────────────────────────────────────

def _record_type(value) -> str | None:
    key = _slug(value)
    key = _RECORD_ALIASES.get(key, key)
    return key if key in RECORDS else None


def _display(kind: str, row) -> str:
    if kind == "agent":
        return row.name
    labels = RECORDS[kind]["label"](row)
    if isinstance(labels, (list, tuple)):
        labels = next((l for l in labels if l), None)
    return str(labels or f"{kind} {row.id}")[:120]


def _agent_specs() -> list:
    import agents
    agents.load_all()
    return list(agents.REGISTRY.values())


def get_record(db, kind: str, record_id):
    """The row of this type with this id, or None."""
    if kind == "agent":
        return next((s for s in _agent_specs() if s.key == str(record_id)), None)
    try:
        rid = int(record_id)
    except (TypeError, ValueError):
        return None
    model = getattr(models, RECORDS[kind]["model"])
    return db.query(model).filter(model.id == rid).first()


def _record_id(kind: str, row):
    return row.key if kind == "agent" else row.id


def _search(db, kind: str, name: str):
    if kind == "agent":
        return business_common.fuzzy_pick(_agent_specs(), lambda s: [s.name, s.key.replace("_", " ")], name)
    model = getattr(models, RECORDS[kind]["model"])
    return business_common.fuzzy_pick(db.query(model).all(), RECORDS[kind]["label"], name)


def find_record(db, kind: str | None, name: str | None, record_id=None) -> dict:
    """``{"record": (type, row)}``, ``{"candidates": [...]}`` when several could be meant,
    or ``{"error": ...}`` when nothing matches."""
    if record_id not in (None, "") and kind:
        row = get_record(db, kind, record_id)
        return {"record": (kind, row)} if row is not None else {"error": f"no {kind.replace('_', ' ')} with id {record_id}"}
    name = str(name or "").strip()
    if not name:
        return {"error": "say which record by name"}
    picked, near = [], []
    for k in ([kind] if kind else _NAME_SEARCH):
        row, scored = _search(db, k, name)
        if row is not None:
            picked.append((scored[0][0], k, row))
        else:
            near += [(score, k, r) for score, r in scored[:3]]
    if len(picked) > 1:
        # The same name on two kinds of record: an exact name wins, otherwise he is asked.
        exact = [p for p in picked if _display(p[1], p[2]).strip().lower() == name.lower()]
        if len(exact) == 1:
            picked = exact
    if len(picked) == 1:
        return {"record": (picked[0][1], picked[0][2])}
    options = sorted(picked or near, key=lambda item: -item[0])[:5]
    if not options:
        what = kind.replace("_", " ") if kind else "record"
        return {"error": f"no {what} matches '{name}'"}
    return {"candidates": [{"type": k, "id": _record_id(k, r), "name": _display(k, r)} for _s, k, r in options]}


# ── Filters ──────────────────────────────────────────────────

def _clean_filter(screen: str, raw) -> dict:
    allowed = SCREENS[screen].get("filters", {})
    out = {}
    for key, value in (raw or {}).items() if isinstance(raw, dict) else []:
        kind = allowed.get(key)
        if kind is None or value in (None, ""):
            continue
        if kind == "bool":
            out[key] = value is True or str(value).strip().lower() in ("true", "yes", "1", "on")
        elif kind == "int":
            try:
                out[key] = int(value)
            except (TypeError, ValueError):
                continue
        else:
            out[key] = str(value)[:120]
    return out


# ── The tool ─────────────────────────────────────────────────

def open_screen(db, screen=None, tab=None, record_type=None, record=None, record_id=None, filter=None):
    """Validate a request to open something and return ``(result, summary)``. The result
    carries a ``ui_directive`` when something opens."""
    kind = _record_type(record_type) if record_type else None
    if record_type and kind is None:
        return ({"error": f"unknown record type '{record_type}'. Allowed: {', '.join(sorted(RECORDS))}"},
                f"unknown record type '{record_type}'")
    target = None
    if record not in (None, "") or record_id not in (None, ""):
        if record_id not in (None, "") and not kind:
            return {"error": "a record id needs its record_type"}, "record id without a type"
        found = find_record(db, kind, record, record_id)
        if "error" in found:
            return {"error": found["error"]}, found["error"]
        if "candidates" in found:
            return ({"ambiguous": True, "candidates": found["candidates"], "asked_for": record},
                    f"several records could be '{record}'")
        target = found["record"]

    if target is not None:
        kind, row = target
        spec = RECORDS[kind]
        key, chosen_tab = spec["screen"], spec["tab"]
    elif screen in (None, ""):
        return ({"error": f"say which screen. Allowed: {', '.join(page_names())}"}, "no screen named")
    else:
        key, chosen_tab, error = resolve_screen(screen, tab)
        if error:
            return {"error": error}, error

    cleaned = _clean_filter(key, filter)
    if SCREENS[key]["kind"] == "stage":
        import orchestrator_tools
        return orchestrator_tools.show_view(db, view=key, params=cleaned)
    if key == "syllabus" and cleaned.get("subject"):
        import syllabus as syl
        code = syl.resolve_subject_code(db, cleaned["subject"])
        if code is None:
            return {"error": f"unknown subject '{cleaned['subject']}'"}, f"unknown subject '{cleaned['subject']}'"
        cleaned["subject"] = code
    if key == "syllabus" and cleaned.get("paper"):
        import syllabus as syl
        cleaned["paper"] = syl.normalise_paper(cleaned["paper"])

    directive = {"screen": key, "tab": chosen_tab, "title": title_of(key, chosen_tab)}
    if cleaned:
        directive["filter"] = cleaned
    label = directive["title"]
    if target is not None:
        kind, row = target
        focus = {"type": kind, "id": _record_id(kind, row), "label": _display(kind, row)}
        parent = RECORDS[kind].get("parent")
        if parent and getattr(row, parent[1], None):
            focus["parent"] = {"type": parent[0], "id": getattr(row, parent[1])}
        directive["record"] = focus
        label = f"{focus['label']} ({kind.replace('_', ' ')}) on {directive['title']}"
    return ({"ui_directive": directive, "screen": key, "tab": chosen_tab, "shown": True,
             "message": f"Opened {label}", "record": directive.get("record")},
            f"opened {label}")


# ── What is on screen ────────────────────────────────────────

def validate_ui_state(db, raw) -> dict | None:
    """The browser's ``ui_state`` reduced to what checks out, or None.

    The page must be a real page. The tab must belong to it. A record must be of a type
    that page shows and must exist. Its name is read here, from the database: nothing the
    browser sent is repeated to the model except a page key and an id that both passed."""
    if not isinstance(raw, dict):
        return None
    page = _slug(raw.get("page"))
    if page not in SCREENS or SCREENS[page]["kind"] != "page":
        return None
    tabs = SCREENS[page].get("tabs") or []
    tab = _slug(raw.get("tab")) if raw.get("tab") else None
    state = {"page": page, "tab": tab if tab in tabs else None}
    record = raw.get("record")
    if isinstance(record, dict):
        kind = _record_type(record.get("type"))
        if kind and RECORDS[kind]["screen"] == page:
            try:
                row = get_record(db, kind, record.get("id"))
            except Exception:  # noqa: BLE001 — a bad id is simply not a record
                row = None
            if row is not None:
                state["record"] = {"type": kind, "id": _record_id(kind, row), "label": _display(kind, row)}
    return state


def describe_ui_state(state: dict | None) -> str:
    """One line for the model, or '' when there is nothing worth saying."""
    if not state:
        return ""
    line = f"[On screen] {title_of(state['page'], state.get('tab'))}"
    record = state.get("record")
    if record:
        line += f" · {record['type'].replace('_', ' ')} {record['id']} \"{record['label']}\" is the open record"
    return line
