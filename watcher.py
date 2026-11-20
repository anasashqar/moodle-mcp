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
import json
import logging
import os
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
from moodle_mcp import data, fmt, timeutil
from moodle_mcp.app import app
from moodle_mcp.client import MoodleError
from moodle_mcp.html import clean_inline, to_text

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
    "label": "ملاحظة/قسم",
    "forum": "منتدى",
    "choice": "استطلاع",
    "book": "كتاب",
}


def _cfg() -> tuple[str, str, str, int]:
    phone = os.environ.get("WHATSAPP_PHONE", "").strip()
    apikey = os.environ.get("CALLMEBOT_APIKEY", "").strip()
    ntfy_topic = os.environ.get("NTFY_TOPIC", "").strip().strip("/")
    interval_min = max(5, int(os.environ.get("WATCH_INTERVAL_MIN", "15")))
    return phone, apikey, ntfy_topic, interval_min


def is_enabled() -> bool:
    phone, apikey, ntfy_topic, _ = _cfg()
    has_channel = bool((phone and apikey) or ntfy_topic)
    return bool(has_channel and os.environ.get("MOODLE_URL") and os.environ.get("MOODLE_TOKEN"))


def active_channels() -> list[str]:
    phone, apikey, ntfy_topic, _ = _cfg()
    ch: list[str] = []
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
) -> tuple[bool, str]:
    """Send an instant push notification via ntfy.sh using JSON (full UTF-8/Arabic + Markdown)."""
    _, _, topic, _ = _cfg()
    if not topic:
        return False, "NTFY_TOPIC is not set"
    server_url = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    payload = {
        "topic": topic,
        "title": title,
        "message": text,
        "priority": priority,
        "markdown": True,
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(server_url, json=payload)
        info = f"HTTP {resp.status_code}: {resp.text[:200]}"
        if resp.status_code != 200:
            log.warning("ntfy send failed: %s", info)
            return False, info
    return True, info


async def send_all(
    text: str,
    title: str = "المودل — تحديث جديد",
    priority: int = 3,
) -> dict[str, Any]:
    """Deliver alert to all configured channels (ntfy and/or WhatsApp)."""
    phone, apikey, topic, _ = _cfg()
    results: dict[str, Any] = {}
    if topic:
        ok, info = await send_ntfy(text, title=title, priority=priority)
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
) -> tuple[list[str], dict[str, Any]]:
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
    if prev_snap is None:
        # First baseline run: don't alert existing items
        return events, new_snap

    new_cmids: set[int] = set()
    # 1) Snapshot diff: added, removed, renamed, date-changed, description-changed, new files
    for m in mods:
        key = str(m.cmid)
        t_ar = _TYPE_AR.get(m.modname, m.modname)
        is_urgent = m.modname in ("assign", "quiz")
        if key not in prev_snap:
            new_cmids.add(m.cmid)
            extra = ""
            if m.dates:
                extra = " (" + " | ".join(f"{lbl}: {timeutil.fmt_short(ts)}" for lbl, ts in m.dates) + ")"
            if m.description:
                snippet = to_text(m.description, max_chars=140)
                if snippet:
                    extra += f"\n  {snippet}"
            prefix = "⚠️ " if is_urgent else "• "
            events.append(f"{prefix}**{t_ar} جديد:** {m.name}{extra}")
        else:
            old = prev_snap[key]
            if m.name != old.get("name"):
                events.append(f"• **تغيير اسم {t_ar}:** {old.get('name')} ← {m.name}")
            if [[lbl, ts] for lbl, ts in m.dates] != old.get("dates"):
                dates_str = " | ".join(f"{lbl}: {timeutil.fmt_short(ts)}" for lbl, ts in m.dates) or "أُزيلت التواريخ"
                prefix = "⚠️ " if is_urgent else "• "
                events.append(f"{prefix}**تعديل موعد {t_ar} ({m.name}):** {dates_str}")
            elif _desc_sig(m.description) != old.get("desc_hash"):
                snippet = to_text(m.description, max_chars=140)
                events.append(f"• **تعديل وصف {t_ar} ({m.name}):** {snippet}")

            old_files = set(old.get("files") or [])
            for f in m.files:
                sig = f"{f.get('filename')}|{f.get('timemodified')}"
                if sig not in old_files:
                    events.append(f"• **ملف جديد:** {f.get('filename')} ({fmt.size(f.get('filesize'))}) — {m.name}")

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
            events.append(f"• **تحديث {t_ar} ({m.name}):** {labels}")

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
                    snippet = to_text(d.get("message"), max_chars=180)
                    events.append(f"• **إعلان ({clean_inline(f.get('name'))}):** {subj} — {who}\n  {snippet}")
                elif modified > since:
                    events.append(f"• **رد جديد ({clean_inline(f.get('name'))}):** {subj}")

    # 4) Grades & teacher feedback
    if isinstance(grades, dict):
        for ug in grades.get("usergrades") or []:
            for it in ug.get("gradeitems") or []:
                graded = int(it.get("gradedategraded") or 0)
                if graded > since and it.get("itemtype") not in ("course", "category") and it.get("graderaw") is not None:
                    fb = to_text(it.get("feedback"), max_chars=160)
                    line = f"🎯 **علامة ({clean_inline(it.get('itemname'))}):** {clean_inline(it.get('gradeformatted'))}"
                    if fb:
                        line += f"\n  ملاحظة: {fb}"
                    events.append(line)

    return events, new_snap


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
                    body = to_text(n.get("smallmessage") or n.get("fullmessage"), max_chars=200)
                    line = f"• **{subj}**"
                    if body and body != subj:
                        line += f"\n  {body}"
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
                    txt = to_text(last.get("text"), max_chars=280)
                    msg_lines.append(f"✉️ **{sender}:**\n  {txt}")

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
                lines.append(
                    f"⚠️ **بعد ~{hrs} ساعة:** {ev_name}"
                    + (f" — {course_name}" if course_name else "")
                    + f" ({timeutil.fmt_short(ts)})"
                )
    return lines, new_reminded


async def run_check_once(send_startup_ping: bool = False) -> dict[str, Any]:
    """Run one full check of Moodle and push WhatsApp notifications if anything changed."""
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

    async def safe_course(c: Any) -> tuple[Any, list[str], dict[str, Any] | None]:
        try:
            ev, snap = await _check_course(
                c.id, c.title, last_check, snapshots.get(str(c.id)) if not is_first_run else None, userid
            )
            return c, ev, snap
        except MoodleError as exc:
            log.warning("Course check failed for %s: %s", c.title, exc)
            return c, [], None

    course_results, (notif_lines, msg_lines, new_notif_ids, new_msg_ts), (rem_lines, new_reminded) = (
        await asyncio.gather(
            asyncio.gather(*(safe_course(c) for c in courses)),
            _check_notifications_and_messages(userid, seen_notif_ids, last_msg_ts, is_first_run),
            _check_upcoming_reminders(reminded, now),
        )
    )

    sections_out: list[str] = []
    updated_courses: list[str] = []
    for c, ev, snap in course_results:
        if snap is not None:
            snapshots[str(c.id)] = snap
        if ev:
            updated_courses.append(c.title)
            sections_out.append(f"**{c.title}**\n" + "\n".join(ev))

    if msg_lines:
        sections_out.append("**رسائل المودل**\n" + "\n".join(msg_lines))
    if notif_lines:
        sections_out.append("**إشعارات المودل**\n" + "\n".join(notif_lines))
    if rem_lines and not is_first_run:
        sections_out.append("**مواعيد قريبة**\n" + "\n".join(rem_lines))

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

    if sections_out:
        message = "\n\n".join(sections_out)
        # Smart title & priority based on content urgency
        has_urgent = bool(rem_lines) or any("⚠️" in s for s in sections_out)
        has_grade_or_msg = bool(msg_lines) or any("🎯" in s for s in sections_out)
        if has_urgent:
            title = "⚠️ المودل — موعد أو اختبار مهم"
            priority = 5 if any("بعد ~1" in s or "بعد ~2" in s for s in rem_lines) else 4
        elif len(updated_courses) == 1 and not msg_lines and not notif_lines:
            title = f"المودل · {updated_courses[0]}"
            priority = 4 if has_grade_or_msg else 3
        elif msg_lines and not updated_courses:
            title = "✉️ رسالة جديدة في المودل"
            priority = 4
        else:
            title = f"المودل — تحديث جديد ({timeutil.fmt_short(now)})"
            priority = 4 if has_grade_or_msg else 3

        delivery = await send_all(message, title=title, priority=priority)
        return {"status": "notified", "updates": len(sections_out), "delivery": delivery}

    return {"status": "no_changes", "courses": len(courses), "channels": active_channels()}


async def watcher_loop() -> None:
    """Background task polling Moodle every WATCH_INTERVAL_MIN minutes."""
    if not is_enabled():
        log.info("Moodle watcher disabled (no NTFY_TOPIC or WHATSAPP_PHONE/CALLMEBOT_APIKEY set).")
        return

    _, _, _, interval_min = _cfg()
    log.info("Moodle watcher started (interval: %d min, channels: %s).", interval_min, active_channels())

    # Short initial delay so server startup finishes cleanly
    await asyncio.sleep(5)
    first = True
    while True:
        try:
            res = await run_check_once(send_startup_ping=first)
            log.info("Watcher check result: %s", res)
            first = False
        except Exception as exc:
            log.exception("Watcher check error: %s", exc)
        await asyncio.sleep(interval_min * 60)
