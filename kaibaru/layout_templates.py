"""Ready-made page_content templates, one JSON file per Club.layout.

The files live in ``kaibaru/layout/`` and are named after the layout key with
"/" replaced by "_" (``bjj/grappling`` -> ``bjj_grappling.json``).  Each file
holds a full ``page_content`` document (header, slideshow, custom sections,
schedule, plans, teacher, join and member sections).
"""
import json
import re
import uuid
from functools import lru_cache
from pathlib import Path

from .models import Club

LAYOUT_DIR = Path(__file__).resolve().parent / "layout"

TEMPLATE_KEYS = [key for key, _label in Club.LAYOUT_CHOICES]


def is_template_key(value):
    return value in TEMPLATE_KEYS


def template_path(layout):
    if not is_template_key(layout):
        raise ValueError(f"Unknown layout template: {layout!r}")
    return LAYOUT_DIR / f"{layout.replace('/', '_')}.json"


def english_template_path(layout):
    """English starter for a membership template, when one exists.

    Salon templates have no English file. Japanese files stay in layout/.
    """
    path = LAYOUT_DIR / "en" / template_path(layout).name
    return path if path.is_file() else None


@lru_cache(maxsize=None)
def _load(layout, language="ja"):
    path = template_path(layout)
    if language == "en":
        english = english_template_path(layout)
        if english is not None:
            path = english
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def load_page_content(layout, language="ja"):
    """Return a fresh page_content dict for the layout template.

    language defaults to Japanese, which is the file in layout/. English
    membership templates live in layout/en/ and are used only when asked.
    """
    if language != "en":
        language = "ja"
    return json.loads(json.dumps(_load(layout, language)))


def club_has_member_section(page_content):
    """True when the page has a member profile section, even if it is hidden."""
    return bool(section_ids_of_type(page_content, "member"))


def section_ids_of_type(page_content, section_type):
    """Ids of sections of one type, from a page_content dict or JSON string."""
    data = page_content
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (TypeError, ValueError):
            return []
    if not isinstance(data, dict):
        return []
    sections = data.get("sections") or {}
    if not isinstance(sections, dict):
        return []
    ids = []
    for section in sections.values():
        if (
            isinstance(section, dict)
            and section.get("type") == section_type
            and section.get("id") is not None
        ):
            ids.append(section["id"])
    return ids


def _as_page(page_content):
    data = page_content
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (TypeError, ValueError):
            return None
    if not isinstance(data, dict):
        return None
    return data


def merge_carried_sections(template_page, old_page_content):
    """Keep event and past sections when a template replaces the page.

    Those sections are how saved events stay on the page. Their ids are kept
    when the new template does not already use them. A clash returns a map of
    old id to new id so the event rows can be pointed at the new section.
    """
    page = json.loads(json.dumps(template_page))
    sections = page.setdefault("sections", {})
    old = _as_page(old_page_content) or {}
    old_sections = old.get("sections") or {}
    if not isinstance(old_sections, dict):
        old_sections = {}

    carried = [
        section
        for section in old_sections.values()
        if isinstance(section, dict) and section.get("type") in {"event", "past"}
    ]
    carried.sort(key=lambda section: (section.get("order") or 0, section.get("id") or 0))

    used_slugs = set()
    used_ids = set()
    orders = []
    for section in sections.values():
        if not isinstance(section, dict):
            continue
        if section.get("slug"):
            used_slugs.add(section["slug"])
        used_slugs.update(section.get("previous_slugs") or [])
        if section.get("id") is not None:
            used_ids.add(int(section["id"]))
        orders.append(int(section.get("order") or 0))

    next_order = (max(orders) if orders else 0) + 1
    highest_id = max(used_ids or [0])
    id_remap = {}

    for section in carried:
        copied = json.loads(json.dumps(section))
        old_id = int(copied["id"])
        new_id = old_id
        if new_id in used_ids:
            new_id = highest_id + 1
            id_remap[old_id] = new_id
        highest_id = max(highest_id, new_id)
        used_ids.add(new_id)
        copied["id"] = new_id
        copied["order"] = next_order
        next_order += 1

        slug = copied.get("slug") or ""
        if slug and slug in used_slugs:
            previous = list(copied.get("previous_slugs") or [])
            if slug not in previous:
                previous.append(slug)
            base = slug
            suffix = 2
            while f"{base}-{suffix}" in used_slugs:
                suffix += 1
            copied["slug"] = f"{base}-{suffix}"
            copied["previous_slugs"] = previous
        if copied.get("slug"):
            used_slugs.add(copied["slug"])
        used_slugs.update(copied.get("previous_slugs") or [])

        sections[str(new_id)] = copied

    page["next_section_id"] = max(int(page.get("next_section_id") or 1), highest_id + 1)
    return page, id_remap


def carry_schedule_sections(merged_page, old_page_content):
    """Keep every schedule the club had when a template replaces the page.

    The old schedules, in page order, take the template's schedules one for
    one, so the first old schedule fills the template's first schedule and so
    on. A club with more schedules than the template keeps the extra ones as
    sections of their own, appended after the rest of the page. Returns the
    page and a map of every old schedule id to the section that now holds it,
    so lessons and service bookings can follow.
    """
    page = json.loads(json.dumps(merged_page))
    sections = page.setdefault("sections", {})
    old = _as_page(old_page_content) or {}
    old_sections = old.get("sections") or {}
    if not isinstance(old_sections, dict):
        old_sections = {}

    def by_position(section):
        return (section.get("order") or 0, section.get("id") or 0)

    old_schedules = sorted(
        (
            section
            for section in old_sections.values()
            if isinstance(section, dict)
            and section.get("type") == "schedule"
            and section.get("id") is not None
        ),
        key=by_position,
    )
    template_ids = [
        int(section["id"])
        for section in sorted(
            (
                section
                for section in sections.values()
                if isinstance(section, dict)
                and section.get("type") == "schedule"
                and section.get("id") is not None
            ),
            key=by_position,
        )
    ]

    used_slugs = set()
    used_ids = set()
    orders = []
    for section in sections.values():
        if not isinstance(section, dict):
            continue
        if section.get("slug"):
            used_slugs.add(section["slug"])
        used_slugs.update(section.get("previous_slugs") or [])
        if section.get("id") is not None:
            used_ids.add(int(section["id"]))
        orders.append(int(section.get("order") or 0))

    next_order = (max(orders) if orders else 0) + 1
    highest_id = max(used_ids or [0])
    schedule_map = {}

    for position, section in enumerate(old_schedules):
        old_id = int(section["id"])
        if position < len(template_ids):
            schedule_map[old_id] = template_ids[position]
            continue

        copied = json.loads(json.dumps(section))
        new_id = old_id
        if new_id in used_ids:
            new_id = highest_id + 1
        highest_id = max(highest_id, new_id)
        used_ids.add(new_id)
        copied["id"] = new_id
        copied["order"] = next_order
        next_order += 1

        slug = copied.get("slug") or ""
        if slug and slug in used_slugs:
            previous = list(copied.get("previous_slugs") or [])
            if slug not in previous:
                previous.append(slug)
            suffix = 2
            while f"{slug}-{suffix}" in used_slugs:
                suffix += 1
            copied["slug"] = f"{slug}-{suffix}"
            copied["previous_slugs"] = previous
        if copied.get("slug"):
            used_slugs.add(copied["slug"])
        used_slugs.update(copied.get("previous_slugs") or [])

        sections[str(new_id)] = copied
        schedule_map[old_id] = new_id

    page["next_section_id"] = max(int(page.get("next_section_id") or 1), highest_id + 1)
    return page, schedule_map


HERO_BOTH = "both"
HERO_SLIDESHOW = "slideshow"
HERO_VIDEO = "video"
HERO_CHOICES = (HERO_BOTH, HERO_SLIDESHOW, HERO_VIDEO)


def is_hero_choice(value):
    return value in HERO_CHOICES


# How a schedule section lays its classes out. "default" is the template's own
# look and is what a schedule without a saved shape uses.
SCHEDULE_SHAPE_DEFAULT = "default"
SCHEDULE_SHAPES = (
    SCHEDULE_SHAPE_DEFAULT,
    "refined_grid",
    "soft_columns",
    "day_cards",
    "day_tabs",
    "compact_table",
)


def is_schedule_shape(value):
    return value in SCHEDULE_SHAPES


def apply_hero(page_content, hero):
    """Choose what opens the page: the picture slides, the video, or both.

    Every template ships with a slideshow followed by a video. ``both`` keeps
    that. ``slideshow`` or ``video`` drops the other one. Section ids are left
    alone so lessons, buttons and the sticky nav keep pointing at the same
    sections; only ``order`` is closed up again.

    A video that ends up as the only opening section takes over the slideshow's
    "ホーム" title, slug and icon so the menu still starts with Home.
    """
    if not is_hero_choice(hero):
        raise ValueError(f"Unknown hero choice: {hero!r}")
    page = json.loads(json.dumps(page_content))
    if hero == HERO_BOTH:
        return page

    sections = page.get("sections") or {}
    drop_type = HERO_VIDEO if hero == HERO_SLIDESHOW else HERO_SLIDESHOW
    dropped = [
        key
        for key, section in sections.items()
        if isinstance(section, dict) and section.get("type") == drop_type
    ]
    removed = [sections.pop(key) for key in dropped]

    if hero == HERO_VIDEO:
        video = next(
            (
                section
                for section in sections.values()
                if isinstance(section, dict) and section.get("type") == HERO_VIDEO
            ),
            None,
        )
        slideshow = next(iter(removed), None)
        if video is not None and slideshow is not None:
            for key in ("title", "slug", "icon"):
                if slideshow.get(key):
                    video[key] = slideshow[key]

    ordered = sorted(
        (section for section in sections.values() if isinstance(section, dict)),
        key=lambda section: (section.get("order") or 0, section.get("id") or 0),
    )
    # The header is not part of 表示順. It stays at 0 so it still opens the page,
    # and the remaining sections are numbered from 1 (Home).
    number = 1
    for section in ordered:
        if section.get("type") == "header":
            section["order"] = 0
        else:
            section["order"] = number
            number += 1

    scrub_sticky_nav(page)
    return page


def page_content_for_club(layout, hero=HERO_SLIDESHOW, language="ja"):
    """Return page_content in the format stored on Club.page_content.

    The site editor stores the document as a JSON *string* inside the
    JSONField and json.loads() it again when sections are edited, so the
    template is serialised the same way.
    """
    page = apply_hero(load_page_content(layout, language), hero)
    return json.dumps(page, ensure_ascii=False)


def clean_sticky_nav(page_content, payload):
    """Validate the bottom buttons stored on a page.

    Each button can hide from its own section. The first section after the
    header cannot be that point, because hiding starts there and would hide
    the button on the opening screen.
    """
    if not isinstance(payload, dict):
        raise ValueError("下のボタンの内容が正しくありません。")
    sections = page_content.get("sections") or {}
    if not isinstance(sections, dict):
        sections = {}
    ordered = sorted(
        (section for section in sections.values() if isinstance(section, dict)),
        key=lambda section: (section.get("order") or 0, section.get("id") or 0),
    )
    flow = [section for section in ordered if section.get("type") != "header"]
    first_id = flow[0].get("id") if flow else None

    def clean_hide(raw):
        if raw in (None, ""):
            return None
        try:
            hide_id = int(raw)
        except (TypeError, ValueError):
            raise ValueError("隠すセクションが正しくありません。")
        target = sections.get(str(hide_id))
        if not isinstance(target, dict) or target.get("type") == "header":
            raise ValueError("そのセクションからは隠せません。")
        if first_id is not None and hide_id == int(first_id):
            raise ValueError("先頭のセクションは、下のボタンを隠す位置にできません。")
        return hide_id

    fallback_style = payload.get("style") if isinstance(payload.get("style"), dict) else {}
    raw_buttons = payload.get("buttons") if "buttons" in payload else []
    if raw_buttons is None:
        raw_buttons = []
    if not isinstance(raw_buttons, list):
        raise ValueError("下のボタンの内容が正しくありません。")
    if len(raw_buttons) > 8:
        raise ValueError("下のボタンは8個までです。")

    cleaned = []
    seen = set()
    for button in raw_buttons:
        if not isinstance(button, dict):
            raise ValueError("下のボタンの内容が正しくありません。")
        label = str(button.get("label") or "").strip()
        if not label or len(label) > 40:
            raise ValueError("ボタンの文字を40字以内で入力してください。")
        kind = button.get("kind")
        raw_id = str(button.get("id") or "").strip()
        if not raw_id or len(raw_id) > 64:
            raw_id = str(uuid.uuid4())
        if raw_id in seen:
            raw_id = str(uuid.uuid4())
        seen.add(raw_id)
        item = {"id": raw_id, "label": label, "kind": kind}
        icon = button.get("icon")
        if icon not in (None, ""):
            if icon not in STICKY_ICONS:
                raise ValueError("アイコンが正しくありません。")
            item["icon"] = icon
            icon_color = button.get("icon_color")
            if isinstance(icon_color, str) and _HEX_COLOR.fullmatch(icon_color.strip()):
                item["icon_color"] = icon_color.strip().lower()
        if kind == "section":
            try:
                section_id = int(button.get("section_id"))
            except (TypeError, ValueError):
                raise ValueError("移動先のセクションを選んでください。")
            target = sections.get(str(section_id))
            if not isinstance(target, dict):
                raise ValueError("移動先のセクションがありません。")
            if target.get("type") == "header":
                raise ValueError("移動先のセクションを選んでください。")
            item["section_id"] = section_id
        elif kind == "link":
            url = str(button.get("url") or "").strip()
            if url and not (url.startswith("http://") or url.startswith("https://")):
                url = "https://" + url
            if not (url.startswith("http://") or url.startswith("https://")) or len(url) > 500:
                raise ValueError("リンクを入力してください。")
            item["url"] = url
        else:
            raise ValueError("ボタンの種類が正しくありません。")
        style_keys = ("shape", "button_color", "text_color", "tray_color")
        if any(key in button for key in style_keys):
            item.update(clean_sticky_style(button))
        else:
            item.update(clean_sticky_style(fallback_style))
        if "hide_from_section_id" in button:
            hide_raw = button.get("hide_from_section_id")
        else:
            hide_raw = payload.get("hide_from_section_id")
        item["hide_from_section_id"] = clean_hide(hide_raw)
        cleaned.append(item)
    return {
        "buttons": cleaned,
    }


STICKY_ICONS = {
    "instagram", "x", "facebook", "youtube", "tiktok", "line", "whatsapp", "website",
    "check", "shield", "info", "award",
    "heart", "thumbsUp", "pointRight", "smile",
    "home", "schedule", "access", "contact", "phone", "time",
    "join", "members", "memberCard", "teacher",
    "payment", "cash", "login", "featured",
    "news", "announcement", "party", "birthday", "gift", "ticket", "camp",
    "trophy", "medal", "ranking", "team", "test", "certificate", "graduation",
    "training", "running", "swimming", "martialArts", "ball", "music", "spa",
    "scissors", "study",
    "faq", "voices", "photos", "movie", "shop", "parking", "kids",
}

_HEX_COLOR = re.compile(r"^#[0-9A-Fa-f]{6}$")
_STICKY_SHAPES = {"pill", "rounded", "square"}


def clean_sticky_style(raw):
    """Keep the look of one bottom button and the background behind it.

    A missing or invalid value falls back to the plain dark button on a
    white background. The background color may be empty when it is transparent.
    """
    if not isinstance(raw, dict):
        raw = {}
    shape = raw.get("shape")
    if shape not in _STICKY_SHAPES:
        shape = "pill"

    def color(key, default):
        value = raw.get(key)
        if isinstance(value, str) and _HEX_COLOR.fullmatch(value.strip()):
            return value.strip().lower()
        return default

    if "tray_color" not in raw:
        tray_color = "#ffffff"
    else:
        tray = raw.get("tray_color")
        if tray in (None, "", "transparent"):
            tray_color = None
        elif isinstance(tray, str) and _HEX_COLOR.fullmatch(tray.strip()):
            tray_color = tray.strip().lower()
        else:
            tray_color = "#ffffff"
    return {
        "shape": shape,
        "button_color": color("button_color", "#1c1917"),
        "text_color": color("text_color", "#ffffff"),
        "tray_color": tray_color,
    }


def scrub_sticky_nav(page_content):
    """Drop bottom buttons that point at a section which no longer exists."""
    sticky = page_content.get("sticky_nav")
    if not isinstance(sticky, dict):
        return
    sections = page_content.get("sections") or {}
    ids = set()
    if isinstance(sections, dict):
        for section in sections.values():
            if isinstance(section, dict) and section.get("id") is not None:
                ids.add(int(section["id"]))
    buttons = []
    for button in sticky.get("buttons") or []:
        if not isinstance(button, dict):
            continue
        if button.get("kind") == "section":
            try:
                section_id = int(button.get("section_id"))
            except (TypeError, ValueError):
                continue
            if section_id not in ids:
                continue
            target = sections.get(str(section_id)) if isinstance(sections, dict) else None
            if isinstance(target, dict) and target.get("type") == "header":
                continue
        buttons.append(button)
    shared_hide = sticky.get("hide_from_section_id")
    ordered = sorted(
        (
            section
            for section in (sections.values() if isinstance(sections, dict) else [])
            if isinstance(section, dict)
        ),
        key=lambda section: (section.get("order") or 0, section.get("id") or 0),
    )
    flow = [section for section in ordered if section.get("type") != "header"]
    first_id = int(flow[0]["id"]) if flow and flow[0].get("id") is not None else None
    for button in buttons:
        raw = button.get("hide_from_section_id", shared_hide)
        try:
            hide = int(raw) if raw not in (None, "") else None
        except (TypeError, ValueError):
            hide = None
        if hide not in ids or (first_id is not None and hide == first_id):
            hide = None
        button["hide_from_section_id"] = hide
    sticky["buttons"] = buttons
    sticky.pop("hide_from_section_id", None)
