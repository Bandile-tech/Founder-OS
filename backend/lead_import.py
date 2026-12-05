"""
Lead import — CSV files and demo-build bundles (lead.json files), previewed then applied.

Primitives: parse_csv, parse_bundle, run
Endpoints:  POST /leads/import/preview, POST /leads/import/run, GET /leads/import/last

One run is one change-log batch, so one Undo takes the whole import back. The preview is
the same code as the run with the transaction rolled back, so what it shows is what the
run does.

A row finds its lead by shop code, then handle, then WhatsApp or phone number (compared
with the country code on), then email, then the exact name. A match updates; nothing is
ever duplicated.

A re-import never overwrites what Bandile changed by hand. Every lead keeps the values the
last import wrote (``import_snapshot_json``). A field is overwritten only while it still
holds that value, or is empty. The stage follows the same rule.

What an import never does: send anything, raise an event or a notification, or create a
draft for a lead that has already been contacted (in the file or in Founder OS). For a
contacted lead the prepared first message is thread history. A message from them is a
thread row and nothing more.
"""

import csv
import hashlib
import io
import json
import re
from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from sqlalchemy.orm import Session

import change_log
import leads
import models
import outreach_channels
import pipeline
import user_clock
from database import get_db

router = APIRouter()

PREVIEW_ROWS = 60

# CSV header (lower-cased, spaces for underscores) → what it fills. "business" and "person"
# are settled once the row is read: the business is the lead's name, the person its owner.
HEADERS = {
    "business": "business", "company": "business", "shop": "business", "shop name": "business",
    "business name": "business", "organisation": "business", "organization": "business",
    "name": "person", "full name": "person", "contact name": "person", "owner": "person",
    "owner name": "person",
    "code": "shop_code", "shop code": "shop_code",
    "handle": "handle", "username": "handle",
    "platform": "platform",
    "sector": "segment", "segment": "segment", "industry": "segment", "category": "segment",
    "town": "location", "city": "location", "location": "location", "area": "location",
    "role": "role", "title": "role",
    "email": "email", "e-mail": "email", "mail": "email",
    "phone": "phone", "mobile": "phone", "tel": "phone", "telephone": "phone", "cell": "phone",
    "number": "phone", "phone maps": "phone", "phone number": "phone",
    "whatsapp": "whatsapp", "wa": "whatsapp",
    "linkedin": "linkedin_url", "website": "website", "site": "website",
    "facebook": "facebook_url", "tiktok": "tiktok_url", "instagram": "instagram_url",
    "social links": "social_links",
    "problem": "evidence_problem", "why fit": "evidence_problem",
    "evidence link": "evidence_link", "evidence": "evidence_link", "maps link": "evidence_link",
    "stated by": "evidence_stated_by",
    "score": "fit_score", "pain": "score_pain", "reach": "score_reach", "online": "score_online",
    "pay": "score_pay",
    "followers": "followers",
    "demo": "demo_url", "demo link": "demo_url", "demo url": "demo_url",
    "offer page": "offer_url", "offer link": "offer_url", "offer url": "offer_url",
    "source": "origin", "origin": "origin",
    "message format": "message_format", "format": "message_format",
    "found at": "found_at", "found": "found_at", "date found": "found_at",
    "status": "stage", "stage": "stage",
    "sent at": "sent_at", "contacted at": "sent_at", "date sent": "sent_at",
    "reason": "stage_reason", "lost reason": "stage_reason",
    "next action": "next_action",
    "notes": "notes", "comment": "notes", "comments": "notes",
}
TARGETS = tuple(sorted(set(HEADERS.values())))

# What a file calls a stage → the stage. Anything else is tried as a stage name.
_STAGE_WORDS = {"sent": "contacted", "messaged": "contacted", "replied": "in_conversation",
                "won": "offer_sent", "not pursued": "lost", "skipped": "lost", "ready": "new",
                "found": "new", "demo ready": "new"}
_ORIGIN_WORDS = {"cold": "cold", "warm": "warm", "referral": "referral", "referred": "referral",
                 "bandile": "warm"}

# Fields an import may write, in the order a preview lists them.
WRITABLE = leads.FIELDS + tuple(k for k in pipeline.CARD_FIELDS if k != "next_action")


def _header_key(header: str) -> str:
    return " ".join(str(header or "").strip().lower().replace("_", " ").replace("-", " ").split())


def _when(value) -> datetime | None:
    """An ISO timestamp or a date, as naive UTC. A bare date is taken as 10:00 UTC (midday
    in Lusaka), so it lands on the right day."""
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        if len(raw) <= 10:
            day = date.fromisoformat(raw)
            return datetime(day.year, day.month, day.day, 10, 0, 0)
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        day = pipeline.clean_date(raw)
        return datetime(day.year, day.month, day.day, 10, 0, 0) if day else None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _stage_of(word) -> str | None:
    low = _header_key(word)
    if not low:
        return None
    return _STAGE_WORDS.get(low) or pipeline.stage_key(low)


def _social(record: dict, text: str) -> None:
    """Pull Facebook, TikTok and Instagram links out of a free-text cell."""
    for url in re.findall(r"https?://[^\s,;|]+", text or ""):
        low = url.lower()
        for site, field in (("facebook.com", "facebook_url"), ("tiktok.com", "tiktok_url"),
                            ("instagram.com", "instagram_url")):
            if site in low:
                record["fields"].setdefault(field, url)


def _blank(label: str = "") -> dict:
    return {"label": label, "fields": {}, "extra": {}, "stage": None, "stage_reason": None,
            "disqualified": False, "sent_at": None, "followed_up_at": None, "first_reply_at": None,
            "needs_reply": None, "thread": [], "draft": None, "followups": None}


# ── Reading a CSV ────────────────────────────────────────────

def parse_csv(text: str, mapping: dict | None = None) -> dict:
    """``{"records": [...], "columns": {header: target}, "unmapped": [headers], "skipped": n}``.
    ``mapping`` ({header: target, or "" to leave a column out}) overrides the header names.
    A column that maps to nothing is kept on the lead as an extra detail, never in notes."""
    rows = list(csv.reader(io.StringIO(text or "")))
    header = [h.strip() for h in rows[0]] if rows else []
    override = {_header_key(k): str(v or "").strip() for k, v in (mapping or {}).items()}
    columns, unmapped = {}, []
    for h in header:
        key = _header_key(h)
        target = override[key] if key in override else HEADERS.get(key)
        if target in TARGETS:
            columns[h] = target
        elif not (key in override and not override[key]):
            unmapped.append(h)
    records, skipped = [], 0
    for raw in rows[1:]:
        record = _blank()
        cells = {}
        for i, h in enumerate(header):
            value = (raw[i] if i < len(raw) else "").strip()
            if not value:
                continue
            target = columns.get(h)
            if target is None:
                if h in unmapped:
                    record["extra"][_header_key(h)] = value
            elif target in cells:
                record["extra"][_header_key(h)] = value        # a second column for one field is kept
            else:
                cells[target] = value
        business, person = cells.pop("business", None), cells.pop("person", None)
        if not business and not person:
            skipped += 1
            continue
        record["fields"]["name"] = business or person
        if business and person:
            record["fields"]["owner_name"] = person
        if "social_links" in cells:
            links = cells.pop("social_links")
            _social(record, links)
            record["extra"]["social links"] = links
        if "stage" in cells:
            word = cells.pop("stage")
            record["stage"] = _stage_of(word)
            if record["stage"] is None:
                record["extra"]["status"] = word
        if "sent_at" in cells:
            record["sent_at"] = _when(cells.pop("sent_at"))
            if record["sent_at"] and record["stage"] in (None, "new", "qualified"):
                record["stage"] = "contacted"
        if "stage_reason" in cells:
            record["stage_reason"] = cells.pop("stage_reason")
        if "origin" in cells:
            word = cells.pop("origin")
            origin = _ORIGIN_WORDS.get(word.strip().lower())
            if origin:
                record["fields"]["origin"] = origin
            else:
                record["extra"]["source"] = word
        record["fields"].update(cells)
        record["label"] = record["fields"]["name"]
        records.append(record)
    return {"records": records, "columns": columns, "unmapped": unmapped, "skipped": skipped}


# ── Reading a bundle ─────────────────────────────────────────

def _page_url(base: str | None, path) -> str | None:
    """The public address of a page a bundle names by its file path."""
    path = str(path or "").strip().replace("\\", "/")
    if not path:
        return None
    if path.startswith(("http://", "https://")):
        return path
    if not base:
        return None
    if "public/" in path:
        path = path.split("public/", 1)[1]
    return base.rstrip("/") + "/" + path.lstrip("/")


def _platform_of(link: str | None) -> str | None:
    low = (link or "").lower()
    for site in ("tiktok", "instagram", "facebook"):
        if f"{site}.com" in low:
            return site
    return None


def parse_bundle(items: list, base_url: str | None = None) -> dict:
    """Records from lead.json objects. Build, review, design, media, shop and video data
    stay demo-build's own and are not read."""
    records, skipped, no_base = [], 0, 0
    for d in items:
        if not isinstance(d, dict) or not str(d.get("business") or "").strip():
            skipped += 1
            continue
        record = _blank(str(d["business"]).strip())
        f = record["fields"]
        f["name"] = record["label"]
        evidence = d.get("evidence") if isinstance(d.get("evidence"), dict) else {}
        scores = d.get("scores") if isinstance(d.get("scores"), dict) else {}
        crm = d.get("crm") if isinstance(d.get("crm"), dict) else {}
        outreach = d.get("outreach") if isinstance(d.get("outreach"), dict) else {}
        settings = ((d.get("shop") or {}).get("settings") or {}) if isinstance(d.get("shop"), dict) else {}
        build = d.get("build") if isinstance(d.get("build"), dict) else {}
        history = d.get("history") if isinstance(d.get("history"), list) else []

        for key, value in (("shop_code", d.get("code")), ("handle", d.get("handle")),
                           ("segment", d.get("sector")), ("location", d.get("town")),
                           ("whatsapp", d.get("whatsapp")), ("fit_score", d.get("score")),
                           ("score_pain", scores.get("pain")), ("score_reach", scores.get("reach")),
                           ("score_online", scores.get("online")), ("score_pay", scores.get("pay")),
                           ("evidence_problem", evidence.get("problem")), ("evidence_link", evidence.get("link")),
                           ("evidence_stated_by", evidence.get("stated_by")), ("notes", evidence.get("notes"))):
            if value not in (None, ""):
                f[key] = value
        platform = str(d.get("platform") or "").strip().lower() or _platform_of(evidence.get("link"))
        handle = pipeline.clean_handle(d.get("handle"))
        if platform:
            f["platform"] = platform
        if handle and platform == "tiktok":
            f["tiktok_url"] = f"https://www.tiktok.com/@{handle}"
        elif handle and platform == "instagram":
            f["instagram_url"] = f"https://www.instagram.com/{handle}"
        for site, field in (("instagram", "instagram_url"), ("facebook", "facebook_url")):
            link = str(settings.get(site) or "").strip()
            if link.startswith("http"):
                f[field] = link
        if history and isinstance(history[0], dict) and history[0].get("at"):
            f["found_at"] = str(history[0]["at"])[:10]
        for field, path in (("demo_url", build.get("page")), ("offer_url", d.get("offer_page"))):
            url = _page_url(base_url, path)
            if url:
                f[field] = url
            elif path:
                no_base += 1
        for key in ("tier", "whatsapp_source"):
            if d.get(key):
                record["extra"][key.replace("_", " ")] = str(d[key])
        if evidence.get("angle"):
            record["extra"]["angle"] = str(evidence["angle"])

        status = str(d.get("status") or "")
        if d.get("skip_reason") or status.startswith("skip"):
            record["stage"], record["disqualified"] = "lost", True
            record["stage_reason"] = str(d.get("skip_reason") or status.replace("_", " ").capitalize())
        record["sent_at"] = _when(crm.get("sent_at"))
        followups_sent = [w for w in (_when(x) for x in (crm.get("followups_sent") or [])) if w]
        record["followed_up_at"] = max(followups_sent) if followups_sent else None
        record["first_reply_at"] = _when(crm.get("first_reply_at"))
        if isinstance(crm.get("needs_reply"), bool):
            record["needs_reply"] = crm["needs_reply"]
        crm_stage = _stage_of(crm.get("stage")) if crm.get("stage") else None
        if crm_stage == "contacted" and record["followed_up_at"]:
            crm_stage = "followed_up"
        if crm_stage is None and record["sent_at"]:
            crm_stage = "followed_up" if record["followed_up_at"] else "contacted"
        if crm_stage and not record["disqualified"]:
            record["stage"] = crm_stage
            if crm_stage == "lost":
                record["stage_reason"] = str(crm.get("lost_reason") or "") or None

        def channel_of(note) -> str:
            return "whatsapp" if "whatsapp" in str(note or "whatsapp").lower() else "other"

        channel = channel_of(crm.get("channel") or outreach.get("channel"))
        for m in crm.get("thread") or []:
            at, body = _when((m or {}).get("at")), str((m or {}).get("text") or "").strip()
            if at and body:
                record["thread"].append({"at": at, "from": "them" if m.get("from") == "them" else "me",
                                         "text": body, "channel": channel})
        message = str(outreach.get("message") or "").strip()
        contacted = record["stage"] not in (None, "new", "qualified") and not record["disqualified"]
        if message and contacted:
            # Already sent: it is history. Added only when the thread does not hold it.
            if record["sent_at"] and not any(m["from"] == "me" for m in record["thread"]):
                record["thread"].insert(0, {"at": record["sent_at"], "from": "me", "text": message,
                                            "channel": channel})
        elif message and not record["disqualified"]:
            record["draft"] = {"body": message, "channel": channel_of(outreach.get("channel"))}
        texts = [str(t).strip() for t in (outreach.get("followups") or []) if str(t or "").strip()]
        if texts:
            record["followups"] = texts
        records.append(record)
    return {"records": records, "skipped": skipped, "links_without_base": no_base}


# ── Matching ─────────────────────────────────────────────────

class _Index:
    """Every lead, findable by the import keys."""

    def __init__(self, db: Session):
        self.by_code, self.by_handle, self.by_number, self.by_email, self.by_name = {}, {}, {}, {}, {}
        for lead in db.query(models.Lead).order_by(models.Lead.id).all():
            self.add(lead)

    def add(self, lead: models.Lead) -> None:
        if lead.shop_code:
            self.by_code.setdefault(lead.shop_code.lower(), lead)
        if lead.handle:
            self.by_handle.setdefault(lead.handle.lower(), lead)
        for number in (lead.whatsapp, lead.phone):
            digits = outreach_channels.whatsapp_digits(number or "")
            if digits:
                self.by_number.setdefault(digits, lead)
        if lead.email:
            self.by_email.setdefault(lead.email.lower(), lead)
        if lead.name:
            self.by_name.setdefault(lead.name.strip().lower(), lead)

    def find(self, fields: dict):
        code = str(fields.get("shop_code") or "").strip().lower()
        if code and code in self.by_code:
            return self.by_code[code], "shop code"
        handle = pipeline.clean_handle(fields.get("handle"))
        if handle and handle in self.by_handle:
            return self.by_handle[handle], "handle"
        for number in (fields.get("whatsapp"), fields.get("phone")):
            digits = outreach_channels.whatsapp_digits(str(number or ""))
            if digits and digits in self.by_number:
                return self.by_number[digits], "number"
        email = leads.normalise_email(fields.get("email"))
        if email and email in self.by_email:
            return self.by_email[email], "email"
        name = str(fields.get("name") or "").strip().lower()
        if name and name in self.by_name:
            return self.by_name[name], "name"
        return None, None


# ── Applying one record ──────────────────────────────────────

def _plain(value):
    return value.isoformat() if isinstance(value, (date, datetime)) else value


def _clean(key: str, value):
    if key in pipeline.CARD_FIELDS:
        return pipeline.clean_card_value(key, value)
    return leads._clean({key: value}).get(key)


def _snapshot(lead: models.Lead) -> dict:
    try:
        data = json.loads(lead.import_snapshot_json) if lead.import_snapshot_json else {}
    except (ValueError, TypeError):
        data = {}
    return data if isinstance(data, dict) else {}


def _apply_stage(lead: models.Lead, record: dict, creating: bool, snap: dict, legacy: bool) -> bool:
    """Set the stage a file gives, with the dates that belong to it. Only while the stage
    is still the one the last import wrote (or the lead is new, or has never left New)."""
    stage = record["stage"]
    if stage is None or stage in pipeline.MONEY_STAGES:
        return False
    current = lead.stage or "new"
    untouched = creating or current == snap.get("stage") or ("stage" not in snap and current == "new" and
                                                             (legacy or lead.status == "new"))
    if not untouched or current == stage:
        return False
    sent = record["sent_at"]
    if stage in ("contacted", "followed_up", "in_conversation", "demo", "offer_sent", "later"):
        if lead.first_contact_at is None:
            lead.first_contact_at = sent or datetime.utcnow()
        lead.last_contact_at = record["followed_up_at"] or sent or lead.last_contact_at
    if stage in ("in_conversation", "demo", "offer_sent"):
        if lead.first_reply_at is None:
            lead.first_reply_at = record["first_reply_at"] or datetime.utcnow()
        lead.needs_reply = bool(record["needs_reply"])
    lead.stage = stage                                   # before the status: the listener keeps it
    status = "disqualified" if record["disqualified"] else pipeline._STATUS_OF_STAGE.get(stage)
    if status and lead.status != status:
        lead.status = status
    lead.stage_reason = (record["stage_reason"] or None) if stage in ("lost", "later") else None
    lead.next_follow_up_at, lead.next_action = None, None
    if stage == "contacted":
        base = (sent or datetime.utcnow()).date()
        lead.next_follow_up_at = base + timedelta(days=pipeline.follow_up_days())
        lead.next_action = "Follow up"
    elif stage == "followed_up":
        lead.last_follow_up_at = record["followed_up_at"] or sent or datetime.utcnow()
    elif stage == "later":
        lead.next_follow_up_at = user_clock.today() + timedelta(days=pipeline.retry_days())
        lead.next_action = "Try again"
    return True


def _apply(db: Session, record: dict, index: _Index, import_id: int) -> dict:
    fields = record["fields"]
    lead, matched_by = index.find(fields)
    creating = lead is None
    if creating:
        lead = models.Lead(name=str(fields["name"]).strip(), source=f"import:{import_id}", status="new",
                           stage="new", created_at=datetime.utcnow(), updated_at=datetime.utcnow())
        db.add(lead)
        before = None
    else:
        before = change_log.snapshot(lead)
    snap = _snapshot(lead)
    # A lead the old importer made has no record of what was imported: all of it was.
    legacy = not creating and not snap and str(lead.source or "").startswith("csv:")
    changed, kept = [], []
    for key in WRITABLE:
        if key not in fields:
            continue
        value = _clean(key, fields[key])
        if value in (None, ""):
            continue
        current = getattr(lead, key)
        if current == value:
            snap[key] = _plain(value)
            continue
        free = (creating or current in (None, "") or legacy
                or (key in snap and _plain(current) == snap[key]))
        if not free:
            kept.append(key)
            continue
        setattr(lead, key, value)
        snap[key] = _plain(value)
        changed.append(key)
    if fields.get("phone") and not lead.whatsapp:
        lead.whatsapp = lead.phone
    if lead.fit_score is None and any(getattr(lead, p) is not None for p in
                                      ("score_pain", "score_reach", "score_online", "score_pay")):
        lead.fit_score = sum(getattr(lead, p) or 0 for p in ("score_pain", "score_reach", "score_online", "score_pay"))

    stage_set = _apply_stage(lead, record, creating, snap, legacy)
    if record["stage"] is not None and (stage_set or (lead.stage or "new") == record["stage"]):
        snap["stage"] = lead.stage
    elif creating:
        snap["stage"] = "new"

    extra = pipeline._extra(lead)
    merged = {**extra, **record["extra"]}
    if record["followups"] is not None:
        merged["followups"] = record["followups"]
    if merged != extra:
        lead.extra_json = json.dumps(merged, ensure_ascii=False, default=str)
        if "extra" not in changed and record["extra"] and not creating:
            changed.append("extra")
    lead.import_snapshot_json = json.dumps(snap, ensure_ascii=False, default=str)
    db.flush()

    if creating:
        change_log.record_create(db, lead, f"Imported lead: {lead.name[:60]}")
        index.add(lead)
    else:
        if changed or stage_set:
            lead.updated_at = datetime.utcnow()
        change_log.record_update(db, lead, before, f"Import updated {lead.name[:60]}")

    # The thread: every dated message once, whoever it is from. Nothing else happens.
    added = 0
    have = {k for (k,) in db.query(models.Communication.import_key).filter(
        models.Communication.lead_id == lead.id, models.Communication.import_key.isnot(None)).all()}
    for m in record["thread"]:
        key = hashlib.sha1(f"{m['at'].isoformat()}|{m['from']}|{m['text']}".encode("utf-8")).hexdigest()
        if key in have:
            continue
        have.add(key)
        row = models.Communication(
            lead_id=lead.id, client_id=lead.client_id, channel=m["channel"],
            direction="in" if m["from"] == "them" else "out", summary=m["text"], occurred_at=m["at"],
            source="import", import_key=key, created_at=datetime.utcnow())
        db.add(row)
        change_log.record_create(db, row, f"Imported message with {lead.name[:40]}")
        added += 1

    # A draft only for a lead nobody has contacted, here or in the file.
    drafted = False
    if (record["draft"] and lead.first_contact_at is None and lead.last_contact_at is None
            and (lead.stage or "new") in ("new", "qualified") and lead.status in ("new", "qualified")
            and db.query(models.OutreachMessage).filter(models.OutreachMessage.lead_id == lead.id).first() is None):
        message = models.OutreachMessage(
            lead_id=lead.id, channel=record["draft"]["channel"], direction="out", body=record["draft"]["body"],
            status="draft", version=1, created_by="import", created_at=datetime.utcnow(),
            updated_at=datetime.utcnow())
        db.add(message)
        change_log.record_create(db, message, f"Imported draft to {lead.name[:50]}")
        drafted = True

    action = "created" if creating else ("updated" if (changed or stage_set or added or drafted) else "unchanged")
    return {"name": lead.name, "lead_id": lead.id, "action": action, "matched_by": matched_by,
            "changed": changed, "kept": kept,
            "stage": pipeline.STAGE_LABELS.get(lead.stage or "new") if (stage_set or creating) else None,
            "messages": added, "draft": drafted}


# ── One record per lead ──────────────────────────────────────

def _keys(fields: dict) -> list:
    """The import keys of a record, strongest first (the order ``_Index.find`` uses)."""
    keys = []
    code = str(fields.get("shop_code") or "").strip().lower()
    if code:
        keys.append(("code", code))
    handle = pipeline.clean_handle(fields.get("handle"))
    if handle:
        keys.append(("handle", handle))
    for number in (fields.get("whatsapp"), fields.get("phone")):
        digits = outreach_channels.whatsapp_digits(str(number or ""))
        if digits:
            keys.append(("number", digits))
    email = leads.normalise_email(fields.get("email"))
    if email:
        keys.append(("email", email))
    name = str(fields.get("name") or "").strip().lower()
    if name:
        keys.append(("name", name))
    return keys


_ORDER = {key: i for i, (key, _) in enumerate(pipeline.STAGES)}


def _merge(first: dict, later: dict) -> dict:
    """Two records of one lead in the same run become one: the later file's values win
    field by field, the stage is the one further along (Later and Lost: the later file's),
    the dates and the thread add up."""
    out = dict(first)
    out["fields"] = {**first["fields"], **{k: v for k, v in later["fields"].items() if v not in (None, "")}}
    out["extra"] = {**first["extra"], **later["extra"]}
    a, b = first["stage"], later["stage"]
    take_later = b is not None and (a is None or b in ("later", "lost") or
                                    (a not in ("later", "lost") and _ORDER.get(b, 0) >= _ORDER.get(a, 0)))
    if take_later:
        for key in ("stage", "stage_reason", "disqualified", "needs_reply"):
            out[key] = later[key]
    for key in ("sent_at", "followed_up_at", "first_reply_at"):
        out[key] = later[key] or first[key]
    out["thread"] = list(first["thread"]) + list(later["thread"])
    out["draft"] = later["draft"] or first["draft"]
    out["followups"] = later["followups"] if later["followups"] is not None else first["followups"]
    return out


def _one_per_lead(records: list) -> list:
    """A lead named in a CSV and in the bundle is written once, so importing the same
    files again finds nothing to change."""
    merged, where = [], {}
    for record in records:
        keys = _keys(record["fields"])
        at = next((where[k] for k in keys if k in where), None)
        if at is None:
            at = len(merged)
            merged.append(record)
        else:
            merged[at] = _merge(merged[at], record)
        for k in _keys(merged[at]["fields"]):
            where.setdefault(k, at)
    return merged


# ── A run ────────────────────────────────────────────────────

def last_base_url(db: Session) -> str | None:
    row = db.query(models.LeadImport).filter(models.LeadImport.demo_base_url.isnot(None)).order_by(
        models.LeadImport.id.desc()).first()
    return row.demo_base_url if row else None


def run(db: Session, files: list, *, demo_base_url: str | None = None, mapping: dict | None = None,
        preview: bool = False) -> dict:
    """Import ``files`` ([(filename, text)]): CSV files first, then lead.json files, so the
    fuller record has the last word. One batch. With ``preview`` everything is rolled back
    and nothing is kept."""
    base = (demo_base_url or "").strip().rstrip("/") or last_base_url(db)
    if base and not base.startswith(("http://", "https://")):
        raise ValueError("the demo site address must start with https://")
    records, columns, unmapped, skipped, no_base, kinds, problems = [], {}, [], 0, 0, set(), []
    bundle_items = []
    for name, text in files:
        low = (name or "").lower()
        if low.endswith(".json"):
            try:
                data = json.loads(text)
            except ValueError:
                problems.append(f"{name}: not valid JSON")
                continue
            bundle_items += data if isinstance(data, list) else [data]
            kinds.add("bundle")
        else:
            parsed = parse_csv(text, mapping)
            if not parsed["records"] and not parsed["columns"]:
                problems.append(f"{name}: no column was recognised")
            records += parsed["records"]
            columns.update(parsed["columns"])
            unmapped += [h for h in parsed["unmapped"] if h not in unmapped]
            skipped += parsed["skipped"]
            kinds.add("csv")
    if bundle_items:
        parsed = parse_bundle(bundle_items, base)
        records += parsed["records"]
        skipped += parsed["skipped"]
        no_base = parsed["links_without_base"]

    with change_log.batch_scope(db, "ui"):
        record_row = models.LeadImport(
            filename=", ".join(n for n, _ in files)[:200] if len(files) <= 3 else f"{len(files)} files",
            kind="+".join(sorted(kinds)) or None, demo_base_url=base, mapping_json=json.dumps(columns),
            batch_id=change_log.current_batch_id(db), created_at=datetime.utcnow())
        db.add(record_row)
        db.flush()
        index = _Index(db)
        rows = [_apply(db, r, index, record_row.id) for r in _one_per_lead(records)]
        # One lead can be in a CSV and in the bundle: it is counted once, by its strongest result.
        rank = {"created": 3, "updated": 2, "unchanged": 1}
        per_lead = {}
        for row in rows:
            seen = per_lead.get(row["lead_id"])
            if seen is None:
                per_lead[row["lead_id"]] = dict(row)
                continue
            if rank[row["action"]] > rank[seen["action"]]:
                seen["action"] = row["action"]
            seen["changed"] = seen["changed"] + [c for c in row["changed"] if c not in seen["changed"]]
            seen["kept"] = [k for k in seen["kept"] + row["kept"] if k not in seen["changed"]]
            seen["kept"] = list(dict.fromkeys(seen["kept"]))
            seen["messages"] += row["messages"]
            seen["draft"] = seen["draft"] or row["draft"]
            seen["stage"] = row["stage"] or seen["stage"]
        merged = list(per_lead.values())
        counts = {a: sum(1 for r in merged if r["action"] == a) for a in ("created", "updated", "unchanged")}
        record_row.created, record_row.updated = counts["created"], counts["updated"]
        record_row.skipped, record_row.total_rows = skipped, len(records) + skipped
        result = {
            "preview": preview, "import_id": None if preview else record_row.id,
            "batch_id": None if preview else change_log.current_batch_id(db),
            **counts, "skipped": skipped, "total_rows": len(records) + skipped,
            "drafts": sum(1 for r in merged if r["draft"]),
            "messages": sum(r["messages"] for r in merged),
            "kept_fields": sum(len(r["kept"]) for r in merged),
            "columns_mapped": columns, "unmapped_columns": unmapped, "targets": list(TARGETS),
            "demo_base_url": base, "links_without_base": no_base, "problems": problems,
            "rows": [{k: v for k, v in r.items() if k != "lead_id" or not preview}
                     for r in sorted(merged, key=lambda r: (-rank[r["action"]], r["name"].lower()))[:PREVIEW_ROWS]],
        }
        if preview:
            db.rollback()
        else:
            db.commit()
    return result


# ── Endpoints ────────────────────────────────────────────────

async def _read(files: list[UploadFile]) -> list:
    out = []
    for f in files:
        raw = await f.read()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("latin-1")
        out.append((f.filename or "file", text))
    return out


def _mapping(raw: str | None) -> dict | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        raise HTTPException(400, "mapping must be a JSON object")
    if not isinstance(parsed, dict):
        raise HTTPException(400, "mapping must be a JSON object")
    return parsed


@router.get("/leads/import/last")
def import_last(db: Session = Depends(get_db)):
    """What the import dialog remembers: the demo site address used last time."""
    return {"demo_base_url": last_base_url(db), "targets": list(TARGETS)}


@router.post("/leads/import/preview")
async def import_preview(files: list[UploadFile] = File(...), demo_base_url: str | None = Form(None),
                         mapping: str | None = Form(None), db: Session = Depends(get_db)):
    """What an import would do. Nothing is kept."""
    try:
        return run(db, await _read(files), demo_base_url=demo_base_url, mapping=_mapping(mapping), preview=True)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.post("/leads/import/run")
async def import_run(files: list[UploadFile] = File(...), demo_base_url: str | None = Form(None),
                     mapping: str | None = Form(None), db: Session = Depends(get_db)):
    """Import the files: one batch, one Undo (``POST /changes/batch/{batch_id}/undo``)."""
    try:
        return run(db, await _read(files), demo_base_url=demo_base_url, mapping=_mapping(mapping))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
