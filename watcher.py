"""Background Moodle watcher that sends WhatsApp alerts via CallMeBot for literally everything new.

Tracks across all current-semester courses:
  1. New, removed, renamed, or modified activities/lectures/labels/assignments/quizzes/pages (via snapshot + check_updates)
  2. New or updated files (PDFs, slides, folders, etc.)
  3. New forum posts & replies (including Announcements)
  4. New grades & teacher feedback
  5. New Moodle popup notifications
  6. New private & group Moodle messages (e.g. instructor broadcasts)
  7. Upcoming deadline reminders (24h and 2h before open/due/close)
"""

from __future__ import annotations

import asyncio
import hashlib
import html as htmllib
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from bs4 import BeautifulSoup
import httpx
import moodle_session
from moodle_mcp import data, fmt, timeutil
from moodle_mcp.app import app
from moodle_mcp.client import MoodleError
from moodle_mcp.html import clean_inline, resolve_mlang, to_text

log = logging.getLogger("moodle_watcher")

_IGNORED_AREAS = {"completion", "outcomes"}
_AREA_AR = {
    "configuration": "تعديل الإعدادات/الوصف",
    "contentfiles": "ملفات جديدة/معدلة",
    "introfiles": "ملفات في الوصف",
    "discussions": "مناقشات جديدة",
    "submissions": "التسليمات",
    "grades": "علامات",
    "gradeitems": "بنود التقييم",
    "questions": "أسئلة",
    "entries": "إدخالات",
    "comments": "تعليقات",
    "pages": "صفحات",
    "chapters": "فصول",
    "attempts": "محاولات",
    "recordings": "تسجيلات",
}
_TYPE_AR = {
    "assign": "واجب",
    "quiz": "اختبار",
    "resource": "ملف",
    "folder": "مجلد",
    "url": "رابط/محاضرة",
    "page": "صفحة",
    "label": "ملاحظة",
    "forum": "منتدى",
    "choice": "استطلاع",
    "book": "كتاب",
}
_NEW_LABEL_AR = {
    "assign": "واجب جديد",
    "quiz": "اختبار جديد",
    "resource": "ملف جديد",
    "folder": "مجلد جديد",
    "url": "محاضرة/رابط جديد",
    "page": "صفحة جديدة",
    "label": "ملاحظة جديدة",
    "forum": "منتدى جديد",
    "choice": "استطلاع جديد",
    "book": "كتاب جديد",
}
_DATE_LABEL_AR = {
    "opens": "يفتح",
    "opened": "فُتح",
    "closes": "يغلق",
    "closed": "أُغلق",
    "due": "آخر موعد",
    "cut-off": "الإغلاق النهائي",
    "cutoff": "الإغلاق النهائي",
    "date": "الموعد",
}
_WEEKDAYS_AR = (
    "الإثنين",
    "الثلاثاء",
    "الأربعاء",
    "الخميس",
    "الجمعة",
    "السبت",
    "الأحد",
)


def _course_url(course_id: int) -> str | None:
    base = os.environ.get("MOODLE_URL", "").strip().rstrip("/")
    return f"{base}/course/view.php?id={course_id}" if base else None


def _ensure_tz() -> None:
    tz_name = os.environ.get("MOODLE_TIMEZONE", "Asia/Gaza").strip()
    if tz_name:
        timeutil.set_timezone(tz_name)


def _fmt_time_ar(dt: Any) -> str:
    h24 = dt.hour
    suffix = "ص" if h24 < 12 else "م"
    h12 = h24 % 12 or 12
    return f"{h12}:{dt.minute:02d} {suffix}"


def _fmt_dt_ar(ts: int | float | None) -> str:
    if not ts or int(ts) <= 0:
        return "—"
    _ensure_tz()
    dt = timeutil.to_dt(ts)
    day_name = _WEEKDAYS_AR[dt.weekday()]
    now_dt = timeutil.now()
    date_part = f"{dt.day:02d}/{dt.month:02d}" if dt.year == now_dt.year else f"{dt.day:02d}/{dt.month:02d}/{dt.year}"
    return f"{day_name} {date_part} · {_fmt_time_ar(dt)}"


def _fmt_dates_block(dates: list[tuple[str, int]]) -> str:
    if not dates:
        return ""
    _ensure_tz()
    # Compact same-day Opens + Closes (typical for timed exams)
    if len(dates) == 2:
        l0, ts0 = dates[0]
        l1, ts1 = dates[1]
        if l0.strip().lower() in ("opens", "opened") and l1.strip().lower() in ("closes", "closed"):
            dt0, dt1 = timeutil.to_dt(ts0), timeutil.to_dt(ts1)
            if dt0.date() == dt1.date():
                day_name = _WEEKDAYS_AR[dt0.weekday()]
                now_dt = timeutil.now()
                date_part = (
                    f"{dt0.day:02d}/{dt0.month:02d}"
                    if dt0.year == now_dt.year
                    else f"{dt0.day:02d}/{dt0.month:02d}/{dt0.year}"
                )
                return f"الموعد: {day_name} {date_part} ({_fmt_time_ar(dt0)} – {_fmt_time_ar(dt1)})"

    parts: list[str] = []
    for lbl, ts in dates:
        lbl_ar = _DATE_LABEL_AR.get(lbl.strip().lower(), lbl.strip())
        parts.append(f"{lbl_ar}: {_fmt_dt_ar(ts)}")
    return "\n".join(parts)


def _html_to_clean_lines(raw_html: str | None) -> str:
    if not raw_html:
        return ""
    text = resolve_mlang(str(raw_html))
    if "<" in text:
        soup = BeautifulSoup(text, "html.parser")
        for tag in soup(["script", "style"]):
            tag.decompose()
        for br in soup.find_all("br"):
            br.replace_with("\n")
        for ol in soup.find_all("ol"):
            for idx, li in enumerate(ol.find_all("li", recursive=False), start=1):
                li.insert(0, f"{idx}. ")
        for ul in soup.find_all("ul"):
            for li in ul.find_all("li", recursive=False):
                li.insert(0, "• ")
        for block in soup.find_all(["p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr"]):
            block.insert_before("\n")
            block.insert_after("\n")
        text = soup.get_text(" ")
    text = htmllib.unescape(text).replace("\xa0", " ")
    lines: list[str] = []
    for raw_line in text.splitlines():
        cleaned = re.sub(r"[ \t]+", " ", raw_line).strip()
        if cleaned:
            lines.append(cleaned)
    return "\n".join(lines)


def _truncate_ar(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    # Prefer breaking at a newline, otherwise at a space
    nl = cut.rfind("\n")
    if nl >= int(max_chars * 0.55):
        cut = cut[:nl]
    else:
        sp = cut.rfind(" ")
        if sp >= int(max_chars * 0.65):
            cut = cut[:sp]
    return cut.rstrip(" ،,.:;-") + "…"


def _format_desc(raw_html: str | None, *, title_to_skip: str = "", max_chars: int = 300) -> str:
    cleaned = _html_to_clean_lines(raw_html)
    if not cleaned:
        return ""
    norm = lambda s: re.sub(r"[\W_]+", "", s, flags=re.UNICODE).lower()
    if title_to_skip and norm(cleaned) == norm(title_to_skip):
        return ""
    return _truncate_ar(cleaned, max_chars)


def _cap_utf8(text: str, max_bytes: int = 3500) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    cut = raw[: max_bytes - 4].decode("utf-8", errors="ignore")
    nl = cut.rfind("\n")
    if nl > len(cut) // 2:
        cut = cut[:nl]
    return cut.rstrip() + "\n…"


def _cfg() -> tuple[str, str, str, int]:
    phone = os.environ.get("WHATSAPP_PHONE", "").strip()
    apikey = os.environ.get("CALLMEBOT_APIKEY", "").strip()
    ntfy_topic = os.environ.get("NTFY_TOPIC", "").strip().strip("/")
    interval_min = max(60, int(os.environ.get("WATCH_INTERVAL_MIN", "60")))  # pages are heavier than API calls
    return phone, apikey, ntfy_topic, interval_min


def _telegram_cfg() -> tuple[str, str]:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    return token, chat_id


def is_enabled() -> bool:
    phone, apikey, ntfy_topic, _ = _cfg()
    tg_token, tg_chat_id = _telegram_cfg()
    has_channel = bool((tg_token and tg_chat_id) or (phone and apikey) or ntfy_topic)
    return bool(has_channel and moodle_session.is_configured())


def active_channels() -> list[str]:
    phone, apikey, ntfy_topic, _ = _cfg()
    tg_token, tg_chat_id = _telegram_cfg()
    ch: list[str] = []
    if tg_token and tg_chat_id:
        ch.append("telegram")
    if ntfy_topic:
        ch.append("ntfy")
    if phone and apikey:
        ch.append("whatsapp")
    return ch


def _state_path() -> Path:
    base = Path(os.environ.get("MOODLE_MCP_STATE_DIR", "/tmp/moodle-state"))
    base.mkdir(parents=True, exist_ok=True)
    return base / "whatsapp_watcher_state.json"


def _load_state() -> dict[str, Any]:
    p = _state_path()
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def _save_state(state: dict[str, Any]) -> None:
    p = _state_path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def _split_chunks(text: str, max_len: int = 1200) -> list[str]:
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        if len(current) + len(line) > max_len and current:
            chunks.append(current.strip())
            current = line
        else:
            current += line
    if current.strip():
        chunks.append(current.strip())
    return chunks


async def send_whatsapp(text: str) -> tuple[bool, str]:
    """Send a WhatsApp message via CallMeBot, chunking long messages safely."""
    phone, apikey, _, _ = _cfg()
    if not phone or not apikey:
        return False, "WHATSAPP_PHONE or CALLMEBOT_APIKEY is not set"

    chunks = _split_chunks(text)
    last_resp = ""
    async with httpx.AsyncClient(timeout=30.0) as client:
        for idx, chunk in enumerate(chunks):
            params = urlencode({"phone": phone, "text": chunk, "apikey": apikey})
            url = f"https://api.callmebot.com/whatsapp.php?{params}"
            resp = await client.get(url)
            last_resp = f"HTTP {resp.status_code}: {resp.text[:200]}"
            if resp.status_code != 200 or "error" in resp.text.lower():
                log.warning("CallMeBot send issue (%d/%d): %s", idx + 1, len(chunks), last_resp)
                if resp.status_code != 200:
                    return False, last_resp
            if idx + 1 < len(chunks):
                await asyncio.sleep(2.5)
    return True, last_resp


async def send_ntfy(
    text: str,
    title: str = "المودل — تحديث جديد",
    priority: int = 3,
    click_url: str | None = None,
) -> tuple[bool, str]:
    """Send an instant push notification via ntfy.sh using JSON (full UTF-8/Arabic + Markdown)."""
    _, _, topic, _ = _cfg()
    if not topic:
        return False, "NTFY_TOPIC is not set"
    server_url = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    payload: dict[str, Any] = {
        "topic": topic,
        "title": title,
        "message": _cap_utf8(text),
        "priority": priority,
        "markdown": True,
    }
    if click_url:
        payload["click"] = click_url
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(server_url, json=payload)
        info = f"HTTP {resp.status_code}: {resp.text[:200]}"
        if resp.status_code != 200:
            log.warning("ntfy send failed: %s", info)
            return False, info
    return True, info


def _md_to_tg_html(text: str) -> str:
    escaped = htmllib.escape(text, quote=False)
    return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped)


async def send_telegram(
    text: str,
    title: str = "المودل — تحديث جديد",
    click_url: str | None = None,
) -> tuple[bool, str]:
    """Send an instant notification via Telegram Bot API (free, no shared-IP limits)."""
    token, chat_id = _telegram_cfg()
    if not token or not chat_id:
        return False, "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not set"

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    chunks = _split_chunks(text, max_len=3500)
    last_info = ""
    async with httpx.AsyncClient(timeout=20.0) as client:
        for idx, chunk in enumerate(chunks):
            body_html = _md_to_tg_html(chunk)
            if idx == 0 and title:
                msg_html = f"<b>{htmllib.escape(title, quote=False)}</b>\n\n{body_html}"
            else:
                msg_html = body_html
            if idx + 1 == len(chunks) and click_url:
                safe_url = htmllib.escape(click_url, quote=True)
                msg_html += f'\n\n<a href="{safe_url}">فتح في المودل</a>'

            payload: dict[str, Any] = {
                "chat_id": chat_id,
                "text": msg_html,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }
            resp = await client.post(url, json=payload)
            if resp.status_code != 200:
                plain = f"{title}\n\n{chunk}" if idx == 0 and title else chunk
                if idx + 1 == len(chunks) and click_url:
                    plain += f"\n\n{click_url}"
                resp = await client.post(
                    url,
                    json={"chat_id": chat_id, "text": plain, "disable_web_page_preview": True},
                )
            last_info = f"HTTP {resp.status_code}: {resp.text[:200]}"
            if resp.status_code != 200:
                log.warning("Telegram send failed (%d/%d): %s", idx + 1, len(chunks), last_info)
                return False, last_info
            if idx + 1 < len(chunks):
                await asyncio.sleep(0.5)
    return True, last_info


async def send_all(
    text: str,
    title: str = "المودل — تحديث جديد",
    priority: int = 3,
    click_url: str | None = None,
) -> dict[str, Any]:
    """Deliver alert to all configured channels (Telegram, ntfy, and/or WhatsApp)."""
    phone, apikey, topic, _ = _cfg()
    tg_token, tg_chat_id = _telegram_cfg()
    results: dict[str, Any] = {}
    if tg_token and tg_chat_id:
        ok, info = await send_telegram(text, title=title, click_url=click_url)
        results["telegram"] = {"ok": ok, "info": info}
    if topic:
        ok, info = await send_ntfy(text, title=title, priority=priority, click_url=click_url)
        results["ntfy"] = {"ok": ok, "info": info}
    if phone and apikey:
        wa_text = f"*{title}*\n\n" + text.replace("**", "*")
        ok, info = await send_whatsapp(wa_text)
        results["whatsapp"] = {"ok": ok, "info": info}
    return results


def _desc_sig(text: str | None) -> str:
    # Hash normalized plain text so dynamic Moodle videojs/YUI element IDs in raw HTML never trigger false diffs.
    return hashlib.sha256(to_text(text or "").encode("utf-8")).hexdigest()[:16]


def _mod_snapshot(mods: list[data.Mod]) -> dict[str, Any]:
    snap: dict[str, Any] = {}
    for m in mods:
        snap[str(m.cmid)] = {
            "name": m.name,
            "type": m.modname,
            "section": m.section_num,
            "section_name": m.section_name,
            "dates": [[lbl, ts] for lbl, ts in m.dates],
            "desc_hash": _desc_sig(m.description),
            "files": sorted(f"{f.get('filename')}|{f.get('timemodified')}" for f in m.files),
        }
    return snap


async def _check_course(
    course_id: int,
    course_title: str,
    since: int,
    prev_snap: dict[str, Any] | None,
    userid: int,
) -> tuple[list[str], dict[str, Any], str | None]:
    sections = await data.contents(course_id)
    mods = data.mods_from_contents(course_id, sections)
    by_cmid = {m.cmid: m for m in mods}
    new_snap = _mod_snapshot(mods)

    check, grades, forums = await asyncio.gather(
        app.client.try_call(
            "core_course_check_updates",
            courseid=course_id,
            ttl=0,
            tocheck=[{"contextlevel": "module", "id": m.cmid, "since": since} for m in mods],
        )
        if mods
        else asyncio.sleep(0, result=None),
        app.client.try_call("gradereport_user_get_grade_items", courseid=course_id, userid=userid, ttl=0),
        app.client.try_call("mod_forum_get_forums_by_courses", courseids=[course_id]),
    )

    events: list[str] = []
    event_urls: list[str] = []
    if prev_snap is None:
        # First baseline run: don't alert existing items
        return events, new_snap, None

    new_cmids: set[int] = set()
    # 1) Snapshot diff: added, removed, renamed, date-changed, description-changed, new files
    for m in mods:
        key = str(m.cmid)
        t_ar = _TYPE_AR.get(m.modname, m.modname)
        new_lbl = _NEW_LABEL_AR.get(m.modname, f"{t_ar} جديد")
        is_urgent = m.modname in ("assign", "quiz")
        desc_limit = 650 if is_urgent else 260
        if key not in prev_snap:
            new_cmids.add(m.cmid)
            prefix = "⚠️ " if is_urgent else "• "
            lines = [f"{prefix}**{new_lbl}:** {m.name}"]
            dates_block = _fmt_dates_block(m.dates)
            if dates_block:
                lines.append(dates_block)
            snippet = _format_desc(m.description, title_to_skip=m.name, max_chars=desc_limit)
            if snippet:
                lines.append(snippet)
            events.append("\n".join(lines))
            if m.url:
                event_urls.append(m.url)
        else:
            old = prev_snap[key]
            if m.name != old.get("name"):
                events.append(f"• **تغيير اسم {t_ar}:** {old.get('name')} ← {m.name}")
                if m.url:
                    event_urls.append(m.url)
            if [[lbl, ts] for lbl, ts in m.dates] != old.get("dates"):
                dates_block = _fmt_dates_block(m.dates) or "أُزيلت التواريخ"
                prefix = "⚠️ " if is_urgent else "• "
                events.append(f"{prefix}**تعديل موعد {t_ar} — {m.name}**\n{dates_block}")
                if m.url:
                    event_urls.append(m.url)
            elif _desc_sig(m.description) != old.get("desc_hash"):
                snippet = _format_desc(m.description, title_to_skip=m.name, max_chars=desc_limit)
                if snippet:
                    events.append(f"• **تعديل وصف {t_ar} — {m.name}**\n{snippet}")
                else:
                    events.append(f"• **تعديل وصف {t_ar}:** {m.name}")
                if m.url:
                    event_urls.append(m.url)

            old_files = set(old.get("files") or [])
            for f in m.files:
                sig = f"{f.get('filename')}|{f.get('timemodified')}"
                if sig not in old_files:
                    events.append(f"• **ملف جديد:** {f.get('filename')} ({fmt.size(f.get('filesize'))}) — {m.name}")
                    if m.url:
                        event_urls.append(m.url)

    for cmid_str, old in prev_snap.items():
        if int(cmid_str) not in by_cmid:
            t_ar = _TYPE_AR.get(old.get("type", ""), old.get("type", ""))
            events.append(f"• **حذف/إخفاء {t_ar}:** {old.get('name')}")

    # 2) Moodle check_updates API (catches internal changes like quiz questions, submissions, etc.)
    if isinstance(check, dict):
        for inst in check.get("instances") or []:
            cmid = int(inst.get("id") or 0)
            m = by_cmid.get(cmid)
            if m is None or cmid in new_cmids:
                continue
            areas = [u.get("name") for u in inst.get("updates") or [] if u.get("name") not in _IGNORED_AREAS]
            if m.modname == "forum":
                areas = [a for a in areas if a != "discussions"]
            if not areas:
                continue
            labels = "، ".join(_AREA_AR.get(a, a) for a in areas)
            t_ar = _TYPE_AR.get(m.modname, m.modname)
            events.append(f"• **تحديث {t_ar} — {m.name}:** {labels}")
            if m.url:
                event_urls.append(m.url)

    # 3) Forum posts & announcements
    forum_list = forums if isinstance(forums, list) else []
    if forum_list:
        calls = [
            ("mod_forum_get_forum_discussions", {"forumid": f["id"], "sortorder": -1, "page": 0, "perpage": 10})
            for f in forum_list
        ]
        results = await app.client.batch(calls, ttl=0)
        for f, res in zip(forum_list, results):
            if isinstance(res, MoodleError) or not isinstance(res, dict):
                continue
            for d in res.get("discussions") or []:
                created = int(d.get("created") or 0)
                modified = int(d.get("timemodified") or 0)
                subj = clean_inline(d.get("subject"))
                who = clean_inline(d.get("userfullname"))
                if created > since:
                    snippet = _format_desc(d.get("message"), title_to_skip=subj, max_chars=500)
                    line = f"• **إعلان جديد:** {subj} — {who}"
                    if snippet:
                        line += f"\n{snippet}"
                    events.append(line)
                elif modified > since:
                    events.append(f"• **رد جديد في المنتدى:** {subj}")

    # 4) Grades & teacher feedback
    if isinstance(grades, dict):
        for ug in grades.get("usergrades") or []:
            for it in ug.get("gradeitems") or []:
                graded = int(it.get("gradedategraded") or 0)
                if graded > since and it.get("itemtype") not in ("course", "category") and it.get("graderaw") is not None:
                    fb = _format_desc(it.get("feedback"), max_chars=260)
                    line = f"🎯 **علامة جديدة — {clean_inline(it.get('itemname'))}:** {clean_inline(it.get('gradeformatted'))}"
                    if fb:
                        line += f"\nملاحظة: {fb}"
                    events.append(line)

    click_url = event_urls[0] if len(set(event_urls)) == 1 else _course_url(course_id)
    return events, new_snap, click_url


async def _check_notifications_and_messages(
    userid: int,
    seen_notif_ids: set[int],
    last_msg_ts: dict[str, int],
    is_first_run: bool,
) -> tuple[list[str], list[str], set[int], dict[str, int]]:
    notif_lines: list[str] = []
    msg_lines: list[str] = []

    notes, convs = await asyncio.gather(
        app.client.try_call(
            "message_popup_get_popup_notifications",
            useridto=userid,
            newestfirst=True,
            limit=25,
            offset=0,
            ttl=0,
        ),
        app.client.try_call("core_message_get_conversations", userid=userid, limitfrom=0, limitnum=20, ttl=0),
    )

    new_notif_ids = set(seen_notif_ids)
    if isinstance(notes, dict):
        for n in notes.get("notifications") or []:
            nid = int(n.get("id") or 0)
            if not nid:
                continue
            if nid not in seen_notif_ids:
                new_notif_ids.add(nid)
                if not is_first_run:
                    subj = clean_inline(n.get("subject"))
                    body = _format_desc(n.get("smallmessage") or n.get("fullmessage"), title_to_skip=subj, max_chars=300)
                    line = f"• **{subj}**"
                    if body:
                        line += f"\n{body}"
                    notif_lines.append(line)

    new_msg_ts = dict(last_msg_ts)
    if isinstance(convs, dict):
        for c in convs.get("conversations") or []:
            cid = str(c.get("id") or "")
            msgs = c.get("messages") or []
            if not cid or not msgs:
                continue
            last = msgs[0]
            ts = int(last.get("timecreated") or 0)
            prev_ts = int(last_msg_ts.get(cid) or 0)
            if ts > prev_ts:
                new_msg_ts[cid] = ts
                # Skip messages sent by the student themselves
                if not is_first_run and int(last.get("useridfrom") or 0) != userid:
                    members = ", ".join(
                        clean_inline(m.get("fullname")) for m in c.get("members") or [] if m.get("id") != userid
                    )
                    sender = clean_inline(c.get("name")) or members or "مدرس"
                    txt = _format_desc(last.get("text"), max_chars=450)
                    msg_lines.append(f"✉️ **{sender}:**\n{txt}")

    return notif_lines, msg_lines, new_notif_ids, new_msg_ts


async def _check_upcoming_reminders(
    reminded: set[str],
    now: int,
) -> tuple[list[str], set[str]]:
    """Send 24h and 2h reminders for upcoming Moodle calendar events/deadlines."""
    lines: list[str] = []
    new_reminded = set(reminded)

    res = await app.client.try_call(
        "core_calendar_get_calendar_upcoming_view",
        ttl=0,
    )
    events = res.get("events") if isinstance(res, dict) else []
    for ev in events or []:
        ev_id = ev.get("id")
        ts = int(ev.get("timestart") or 0)
        if not ev_id or ts <= now:
            continue
        diff = ts - now
        course_name = clean_inline((ev.get("course") or {}).get("fullname") or "")
        ev_name = clean_inline(ev.get("name") or "")
        for label, window_sec in (("24h", 24 * 3600), ("2h", 2 * 3600)):
            key = f"{ev_id}:{label}"
            if diff <= window_sec and key not in new_reminded:
                new_reminded.add(key)
                hrs = max(1, round(diff / 3600))
                line = f"⚠️ **بعد ~{hrs} ساعة:** {ev_name}"
                if course_name:
                    line += f" — {course_name}"
                line += f"\nالموعد: {_fmt_dt_ar(ts)}"
                lines.append(line)
    return lines, new_reminded


async def run_check_once(send_startup_ping: bool = False) -> dict[str, Any]:
    """Run one full check of Moodle and push notifications if anything changed."""
    moodle_session.RESOLVE_FILES.set(False)
    state = _load_state()
    is_first_run = not bool(state.get("initialized"))
    now = int(time.time())
    last_check = int(state.get("last_check") or now)

    courses = await app.courses.select("current")
    userid = await app.client.userid()

    snapshots: dict[str, Any] = state.get("snapshots") or {}
    seen_notif_ids: set[int] = set(state.get("seen_notif_ids") or [])
    last_msg_ts: dict[str, int] = state.get("last_msg_ts") or {}
    reminded: set[str] = set(state.get("reminded") or [])

    async def safe_course(c: Any) -> tuple[Any, list[str], dict[str, Any] | None, str | None]:
        try:
            ev, snap, url = await _check_course(
                c.id, c.title, last_check, snapshots.get(str(c.id)) if not is_first_run else None, userid
            )
            return c, ev, snap, url
        except MoodleError as exc:
            log.warning("Course check failed for %s: %s", c.title, exc)
            return c, [], None, None

    course_results, (notif_lines, msg_lines, new_notif_ids, new_msg_ts), (rem_lines, new_reminded) = (
        await asyncio.gather(
            asyncio.gather(*(safe_course(c) for c in courses)),
            _check_notifications_and_messages(userid, seen_notif_ids, last_msg_ts, is_first_run),
            _check_upcoming_reminders(reminded, now),
        )
    )

    course_updates: list[tuple[str, list[str], str | None]] = []
    for c, ev, snap, url in course_results:
        if snap is not None:
            snapshots[str(c.id)] = snap
        if ev:
            course_updates.append((c.title, ev, url))

    extra_sections: list[str] = []
    if msg_lines:
        extra_sections.append("**رسائل المودل**\n" + "\n\n".join(msg_lines))
    if notif_lines:
        extra_sections.append("**إشعارات المودل**\n" + "\n\n".join(notif_lines))
    if rem_lines and not is_first_run:
        extra_sections.append("**مواعيد قريبة**\n" + "\n\n".join(rem_lines))

    # Persist updated state
    state.update(
        {
            "initialized": True,
            "last_check": now,
            "snapshots": snapshots,
            "seen_notif_ids": sorted(new_notif_ids)[-200:],
            "last_msg_ts": new_msg_ts,
            "reminded": sorted(new_reminded)[-200:],
        }
    )
    _save_state(state)

    if is_first_run:
        if send_startup_ping and is_enabled():
            await send_all(
                f"تتم الآن مراقبة **{len(courses)} مساقات** مع الرسائل، الإشعارات، العلامات، والمواعيد.\n"
                f"سيصلك تنبيه تلقائي فور نزول أي جديد.",
                title="مراقب المودل — جاهز",
                priority=3,
            )
        return {"status": "initialized", "courses": len(courses), "sent": send_startup_ping, "channels": active_channels()}

    if course_updates or extra_sections:
        single_course_only = len(course_updates) == 1 and not extra_sections
        click_url: str | None = None
        if single_course_only:
            c_title, ev, click_url = course_updates[0]
            # Course name goes in notification title only (never duplicated in body)
            message = "\n\n".join(ev)
        else:
            sections_out = [f"**{c_title}**\n" + "\n\n".join(ev) for c_title, ev, _ in course_updates]
            sections_out.extend(extra_sections)
            message = "\n\n".join(sections_out)

        # Smart title & priority based on content urgency
        has_urgent = bool(rem_lines and not is_first_run) or ("⚠️" in message)
        has_grade_or_msg = bool(msg_lines) or ("🎯" in message)
        if single_course_only:
            c_title = course_updates[0][0]
            if has_urgent:
                title = f"⚠️ {c_title} — موعد أو اختبار"
                priority = 4
            else:
                title = f"المودل · {c_title}"
                priority = 4 if has_grade_or_msg else 3
        elif has_urgent:
            title = "⚠️ المودل — موعد أو اختبار مهم"
            priority = 5 if any("بعد ~1" in s or "بعد ~2" in s for s in rem_lines) else 4
        elif msg_lines and not course_updates:
            title = "✉️ رسالة جديدة في المودل"
            priority = 4
        else:
            title = f"المودل — تحديث جديد ({_fmt_dt_ar(now)})"
            priority = 4 if has_grade_or_msg else 3

        delivery = await send_all(message, title=title, priority=priority, click_url=click_url)
        return {"status": "notified", "updates": len(course_updates) + len(extra_sections), "delivery": delivery}

    return {"status": "no_changes", "courses": len(courses), "channels": active_channels()}


def _is_quiet_hour() -> bool:
    """No background checks at night (MOODLE_QUIET_HOURS="start-end", local time)."""
    start, _, end = os.environ.get("MOODLE_QUIET_HOURS", "0-6").partition("-")
    if not (start.isdigit() and end.isdigit()):
        return False
    _ensure_tz()
    return int(start) <= timeutil.now().hour < int(end)


async def watcher_loop() -> None:
    """Background task polling Moodle every WATCH_INTERVAL_MIN minutes."""
    while not is_enabled():  # the account may be added later from the control page
        await asyncio.sleep(60)

    _, _, _, interval_min = _cfg()
    ping_on_start = os.environ.get("SEND_STARTUP_PING", "").strip().lower() in ("1", "true", "yes")
    log.info("Moodle watcher started (interval: %d min, channels: %s).", interval_min, active_channels())

    # Short initial delay so server startup finishes cleanly
    await asyncio.sleep(5)
    first = True
    warned = False
    while True:
        try:
            if not _is_quiet_hour():
                res = await run_check_once(send_startup_ping=first and ping_on_start)
                log.info("Watcher check result: %s", res)
                first = warned = False
        except Exception as exc:
            log.exception("Watcher check error: %s", exc)
            if not warned and getattr(exc, "errorcode", "") in ("badlogin", "nologin", "loginfailed", "loginpage"):
                warned = True
                await send_all("تعذر الدخول إلى المودل. تحقق من اسم المستخدم وكلمة المرور.", title="مراقب المودل — توقف", priority=4)
        await asyncio.sleep(interval_min * 60)
