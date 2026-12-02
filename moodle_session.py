"""Moodle through a normal web session (cookie) instead of a web-service token.

The rest of the project keeps calling the same web-service function names; this module answers them from
Moodle's own in-page AJAX service where it is allowed, and by reading the site's pages where it is not.
Only read operations are ever sent.

Env (a local .env file is read too): MOODLE_URL, MOODLE_USERNAME, MOODLE_PASSWORD, MOODLE_SESSION
(optional starting cookie), MOODLE_MIN_INTERVAL (seconds between requests, default 3).
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup

log = logging.getLogger("moodle_session")
USER_AGENT = "moodle-mcp/2.0 (personal student client)"
LOGIN_BLOCK_SECONDS = 6 * 3600  # after a rejected password: never hammer the login form
CHECK_EVERY = 600

# The watcher turns this off: resolving every file costs one extra request per resource.
RESOLVE_FILES: contextvars.ContextVar[bool] = contextvars.ContextVar("resolve_files", default=True)


def env_file() -> Path:
    custom = os.environ.get("MOODLE_ENV_FILE")
    return Path(custom) if custom else Path(__file__).with_name(".env")


def save_env(values: dict[str, str]) -> None:
    """Set keys in the local .env file (other lines are kept) and in this process."""
    if any("\n" in v or "\r" in v for v in values.values()):
        raise ValueError("values cannot contain line breaks")
    path = env_file()
    lines = path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []
    left = dict(values)
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if key in left:
            lines[i] = f'{key}="{left.pop(key)}"'
    lines += [f'{key}="{value}"' for key, value in left.items()]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.environ.update(values)


def load_env_file() -> None:
    path = env_file()
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            value = value.strip()
            if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            os.environ.setdefault(key.strip(), value)


def is_configured() -> bool:
    has_login = os.environ.get("MOODLE_USERNAME") and os.environ.get("MOODLE_PASSWORD")
    return bool(os.environ.get("MOODLE_URL") and (has_login or os.environ.get("MOODLE_SESSION")))


class SessionError(Exception):
    def __init__(self, message: str, code: str = "session", function: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.function = function


# ------------------------------------------------------------------ transport


class MoodleSession:
    def __init__(self, base: str, state_dir: Path | None = None) -> None:
        self.base = base.rstrip("/")
        self.host = urlsplit(self.base).hostname or ""
        self.interval = max(1.0, float(os.environ.get("MOODLE_MIN_INTERVAL", "3")))
        folder = state_dir or Path(os.environ.get("MOODLE_MCP_STATE_DIR", "~/.local/state/moodle-mcp")).expanduser()
        folder.mkdir(parents=True, exist_ok=True)
        self.state_file = folder / "web_cookie.json"
        self.state: dict[str, Any] = {}
        if self.state_file.exists():
            try:
                self.state = json.loads(self.state_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self.state = {}
        self.cookie: str = self.state.get("cookie") or os.environ.get("MOODLE_SESSION", "").strip()
        self.sesskey = ""
        self.userid = 0
        self.fullname = ""
        self.sitename = ""
        self._checked = 0.0
        self._last_request = 0.0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._http: httpx.AsyncClient | None = None
        self._net: asyncio.Lock | None = None
        self._auth: asyncio.Lock | None = None

    def save(self) -> None:
        self.state["cookie"] = self.cookie
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.state_file)

    def forget_login(self) -> None:
        """Drop the saved cookie and any pause, so the next request signs in with the current account."""
        self.cookie, self.sesskey, self._checked = "", "", 0.0
        self.state.pop("blocked_until", None)
        if self._http is not None:
            self._set_cookie()
        self.save()

    def _client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if self._http is None or self._loop is not loop:
            self._loop = loop
            self._net = asyncio.Lock()
            self._auth = asyncio.Lock()
            self._http = httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=30.0), headers={"User-Agent": USER_AGENT})
            self._set_cookie()
        return self._http

    def _set_cookie(self) -> None:
        assert self._http is not None
        self._http.cookies.clear()
        if self.cookie:
            self._http.cookies.set("MoodleSession", self.cookie, domain=self.host, path="/")

    def _keep_cookie(self) -> None:
        assert self._http is not None
        values = [c.value for c in self._http.cookies.jar if c.name == "MoodleSession" and c.value]
        if values and values[-1] != self.cookie:
            self.cookie = values[-1]
            self.save()

    async def send(self, method: str, path: str, *, follow: bool = True, **kwargs: Any) -> httpx.Response:
        """One request at a time, with a fixed pause between requests."""
        http = self._client()
        assert self._net is not None
        url = path if path.startswith("http") else self.base + path
        if (urlsplit(url).hostname or "") != self.host or not url.startswith("https://"):
            raise SessionError(f"refusing to contact {url[:80]}", "badhost")
        async with self._net:
            wait = self.interval - (time.monotonic() - self._last_request)
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                for _ in range(6):  # redirects are followed by hand so they can never leave the site
                    resp = await http.request(method, url, follow_redirects=False, **kwargs)
                    target = resp.headers.get("location")
                    if not (follow and resp.is_redirect and target):
                        break
                    nxt = str(resp.url.join(target))
                    if (urlsplit(nxt).hostname or "") != self.host:
                        break
                    url, method, kwargs = nxt, "GET", {}
            except httpx.HTTPError as exc:
                raise SessionError(f"cannot reach Moodle ({type(exc).__name__})", "network") from exc
            finally:
                self._last_request = time.monotonic()
        self._keep_cookie()
        if resp.status_code >= 500:
            raise SessionError(f"Moodle answered HTTP {resp.status_code}", "network")
        return resp

    @staticmethod
    def _wants_login(resp: httpx.Response) -> bool:
        if resp.is_redirect:
            return "/login/" in resp.headers.get("location", "")
        return resp.url.path.startswith("/login/")

    def _read_identity(self, page: str) -> bool:
        key = re.search(r'"sesskey":"([^"]+)"', page)
        uid = re.search(r'"userId":\s*(\d+)', page) or re.search(r'data-user-?id="(\d+)"', page, re.I)
        if not key or not uid or int(uid.group(1)) <= 1:
            return False
        self.sesskey, self.userid = key.group(1), int(uid.group(1))
        soup = BeautifulSoup(page, "html.parser")
        name = soup.select_one(".usermenu .usertext, .logininfo a")
        menu = re.search(r'"fullname":"((?:[^"\\]|\\.)*)"', page)
        if name:
            self.fullname = name.get_text(" ", strip=True)
        elif menu:
            self.fullname = json.loads(f'"{menu.group(1)}"')
        title = soup.title.get_text(strip=True) if soup.title else ""
        self.sitename = title.split("|")[-1].strip() or self.host
        self._checked = time.monotonic()
        return True

    async def ensure(self, force: bool = False) -> None:
        self._client()
        assert self._auth is not None
        async with self._auth:
            if not force and self.sesskey and time.monotonic() - self._checked < CHECK_EVERY:
                return
            if self.cookie:
                resp = await self.send("GET", "/my/")
                if not self._wants_login(resp) and self._read_identity(resp.text):
                    return
            await self._login()

    async def _login(self) -> None:
        user, password = os.environ.get("MOODLE_USERNAME", "").strip(), os.environ.get("MOODLE_PASSWORD", "")
        if not user or not password:
            raise SessionError("The session expired and MOODLE_USERNAME / MOODLE_PASSWORD are not set.", "nologin")
        left = float(self.state.get("blocked_until") or 0) - time.time()
        if left > 0:
            raise SessionError(f"Login paused for {int(left // 60) + 1} min after a rejected attempt.", "blocked")
        self.cookie, self.sesskey = "", ""
        self._set_cookie()
        page = await self.send("GET", "/login/index.php")
        token = BeautifulSoup(page.text, "html.parser").select_one('input[name="logintoken"]')
        if token is None:
            raise SessionError("The login page has no logintoken field (the site changed).", "loginpage")
        resp = await self.send(
            "POST", "/login/index.php",
            data={"anchor": "", "logintoken": token.get("value", ""), "username": user, "password": password},
        )
        if resp.url.path.endswith("/login/index.php") and 'name="logintoken"' in resp.text:
            self.state["blocked_until"] = time.time() + LOGIN_BLOCK_SECONDS
            self.save()
            raise SessionError("Moodle rejected the username or password.", "badlogin")
        home = await self.send("GET", "/my/")
        if self._wants_login(home) or not self._read_identity(home.text):
            raise SessionError("Logged in but no session was created.", "loginfailed")
        self.state.pop("blocked_until", None)
        self.save()
        log.info("New Moodle web session created.")

    async def page(self, path: str) -> httpx.Response:
        await self.ensure()
        resp = await self.send("GET", path)
        if self._wants_login(resp):
            await self.ensure(force=True)
            resp = await self.send("GET", path)
        if resp.status_code >= 400:
            raise SessionError(f"HTTP {resp.status_code} for {path}", str(resp.status_code))
        return resp

    async def html(self, path: str) -> BeautifulSoup:
        return BeautifulSoup((await self.page(path)).text, "html.parser")

    async def ajax(self, function: str, args: dict[str, Any]) -> Any:
        for attempt in (1, 2):
            await self.ensure()
            resp = await self.send(
                "POST", "/lib/ajax/service.php", params={"sesskey": self.sesskey, "info": function},
                json=[{"index": 0, "methodname": function, "args": args}],
            )
            try:
                body = resp.json()
            except ValueError as exc:
                raise SessionError("unexpected answer from the AJAX service", "badjson", function) from exc
            item = body[0] if isinstance(body, list) else body
            if not item.get("error"):
                return item.get("data")
            error = item.get("exception") if isinstance(item.get("exception"), dict) else item
            code = str(error.get("errorcode") or "unknown")
            if attempt == 1 and code in ("servicerequireslogin", "invalidsesskey", "requireloginerror"):
                await self.ensure(force=True)
                continue
            raise SessionError(str(error.get("message") or error.get("error") or code), code, function)
        raise SessionError("session could not be renewed", "session", function)


# ------------------------------------------------------------------ parsing helpers

_MONTHS = {
    name: number
    for number, names in enumerate(
        (
            "january يناير كانون_الثاني", "february فبراير شباط", "march مارس آذار اذار", "april أبريل ابريل إبريل نيسان",
            "may مايو أيار ايار", "june يونيو يونيه حزيران", "july يوليو يوليه تموز", "august أغسطس اغسطس آب",
            "september سبتمبر أيلول ايلول", "october أكتوبر اكتوبر تشرين_الأول تشرين_الاول", "november نوفمبر تشرين_الثاني",
            "december ديسمبر كانون_الأول كانون_الاول",
        ),
        start=1,
    )
    for name in names.split()
}
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def parse_date(text: str) -> int:
    """Best effort for Moodle's long dates in Arabic or English. 0 when unsure."""
    s = text.translate(_DIGITS).lower()
    for name in sorted(_MONTHS, key=len, reverse=True):
        found = re.search(rf"(\d{{1,2}})\s+{name.replace('_', ' ')}\s*[،,]?\s*(\d{{4}})", s)
        if not found:
            continue
        hour, minute = 0, 0
        clock = re.search(r"(\d{1,2}):(\d{2})\s*(am|pm|ص|م)?", s[found.end():])
        if clock:
            hour, minute = int(clock.group(1)), int(clock.group(2))
            if clock.group(3) in ("pm", "م") and hour < 12:
                hour += 12
            if clock.group(3) in ("am", "ص") and hour == 12:
                hour = 0
        zone = ZoneInfo(os.environ.get("MOODLE_TIMEZONE", "Asia/Gaza"))
        try:
            return int(datetime(int(found.group(2)), _MONTHS[name], int(found.group(1)), hour, minute, tzinfo=zone).timestamp())
        except ValueError:
            return 0
    return 0


def _text(node: Any) -> str:
    return re.sub(r"\s+", " ", node.get_text(" ", strip=True)) if node is not None else ""


def _int_param(url: str, name: str = "id") -> int:
    found = re.search(rf"[?&]{name}=(\d+)", url or "")
    return int(found.group(1)) if found else 0


def _number(text: str) -> float | None:
    found = re.search(r"-?\d+(?:[.,]\d+)?", (text or "").translate(_DIGITS))
    return float(found.group(0).replace(",", ".")) if found else None


def _file_entry(url: str, name: str = "") -> dict[str, Any]:
    clean = url.split("?")[0]
    return {"type": "file", "filename": name or unquote(clean.rsplit("/", 1)[-1]), "filepath": "/", "filesize": 0,
            "timemodified": 0, "fileurl": url, "mimetype": ""}


def parse_dates(node: Any) -> list[tuple[str, str, int]]:
    out = []
    box = node.select_one('[data-region="activity-dates"]') if node is not None else None
    if box is None:
        return out
    for strong in box.select("strong"):
        label = _text(strong).rstrip(":：")
        value = _text(strong.parent).replace(_text(strong), "", 1).strip()
        out.append((label, value, parse_date(value)))
    return out


def parse_grade_table(soup: BeautifulSoup) -> list[dict[str, Any]]:
    table = soup.select_one("table.user-grade")
    if table is None:
        return []
    items: list[dict[str, Any]] = []
    for row in table.select("tbody tr"):
        name = row.select_one(".column-itemname")
        grade = row.select_one("td.column-grade")
        if name is None or grade is None:
            continue
        title_node = name.select_one(".gradeitemheader") or name.select_one(".rowtitle") or name
        link = name.select_one('a[href*="/mod/"]')
        shown = _text(grade.select_one(".d-flex > div") or grade)
        classes = " ".join(name.get("class", []))
        total = "baggt" in classes
        kind = ("course" if "level1" in classes else "category") if total else ("mod" if link else "manual")
        limits = re.findall(r"-?\d+(?:\.\d+)?", _text(row.select_one("td.column-range")).translate(_DIGITS))
        value = None if shown in ("", "-", "–") else _number(shown)
        if value is None and shown not in ("", "-", "–"):
            value = 0.0  # a scale or text grade still counts as graded
        items.append(
            {
                "id": len(items) + 1,
                "itemname": _text(title_node),
                "itemtype": kind,
                "cmid": _int_param(link.get("href", "")) if link else 0,
                "gradeformatted": shown,
                "graderaw": value,
                "grademin": float(limits[0]) if len(limits) >= 2 else 0,
                "grademax": float(limits[1]) if len(limits) >= 2 else 0,
                "rangeformatted": _text(row.select_one("td.column-range")),
                "weightformatted": _text(row.select_one("td.column-weight")),
                "feedback": (row.select_one("td.column-feedback").decode_contents()
                             if _text(row.select_one("td.column-feedback")) not in ("", "-") else ""),
                "gradedategraded": 0,
            }
        )
    return items


def parse_overview(soup: BeautifulSoup) -> list[dict[str, Any]]:
    out = []
    for row in soup.select("table#overview-grade tbody tr"):
        link = row.select_one('a[href*="mode=grade"]')
        cells = row.select("td")
        if link is not None and len(cells) >= 2:
            out.append({"courseid": _int_param(link.get("href", "")), "grade": _text(cells[1])})
    return out


def parse_discussions(soup: BeautifulSoup) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[int] = set()
    for link in soup.select('a[href*="discuss.php?d="]'):
        did = _int_param(link.get("href", ""), "d")
        row = link.find_parent(attrs={"data-region": "discussion-list-item"}) or link.find_parent("tr") or link.find_parent("article")
        subject = _text(link)
        if not did or did in seen or row is None or not subject:
            continue
        seen.add(did)
        stamps = [int(t["data-timestamp"]) for t in row.select("[data-timestamp]") if str(t.get("data-timestamp", "")).isdigit()]
        if not stamps:
            stamps = [s for s in (parse_date(_text(t)) for t in row.select("time")) if s]
        author = row.select_one(".author-info .text-truncate, td.author .text-truncate, .author a, td.author")
        replies = row.select_one("td.text-center span")
        out.append(
            {
                "id": did, "discussion": did, "name": subject, "subject": subject,
                "userfullname": _text(author), "created": min(stamps) if stamps else 0,
                "timemodified": max(stamps) if stamps else 0, "numreplies": int(_number(_text(replies)) or 0),
                "message": "",
            }
        )
    return out


# ------------------------------------------------------------------ web-service names -> web pages

# Known to be closed to the in-page AJAX service: never even try them.
_CLOSED = {"core_course_get_contents", "core_course_check_updates", "mod_assign_get_assignments",
           "mod_assign_get_submission_status", "core_group_get_course_user_groups", "tool_mobile_get_content",
           "core_grades_get_gradeitems"}


class MoodleWeb:
    def __init__(self, session: MoodleSession) -> None:
        self.s = session
        self.closed = set(_CLOSED)
        self._states: dict[int, tuple[float, dict[str, Any]]] = {}

    async def call(self, function: str, params: dict[str, Any]) -> Any:
        handler = getattr(self, "ws_" + function, None)
        if handler is not None:
            return await handler(**params)
        if function in self.closed or "_get_" not in function:  # read-only pass-through
            raise SessionError("not available through the web session", "servicenotavailable", function)
        try:
            return await self.s.ajax(function, params)
        except SessionError as exc:
            if exc.code == "servicenotavailable":
                self.closed.add(function)
            raise

    async def ws_core_webservice_get_site_info(self, **_: Any) -> dict[str, Any]:
        await self.s.ensure()
        return {"userid": self.s.userid, "fullname": self.s.fullname, "username": os.environ.get("MOODLE_USERNAME", ""),
                "sitename": self.s.sitename, "release": "web session", "functions": [], "downloadfiles": 1}

    async def ws_core_enrol_get_users_courses(self, **_: Any) -> list[dict[str, Any]]:
        data = await self.s.ajax("core_course_get_enrolled_courses_by_timeline_classification",
                                 {"classification": "all", "limit": 0, "offset": 0, "sort": "fullname"})
        return data.get("courses") or []

    async def state(self, course_id: int) -> dict[str, Any]:
        cached = self._states.get(course_id)
        if cached and time.monotonic() - cached[0] < 120:
            return cached[1]
        data = await self.s.ajax("core_courseformat_get_state", {"courseid": course_id})
        data = json.loads(data) if isinstance(data, str) else data
        self._states[course_id] = (time.monotonic(), data)
        return data

    async def resource_files(self, cmid: int) -> list[dict[str, Any]]:
        known = self.s.state.setdefault("files", {})
        if str(cmid) in known:
            return [_file_entry(u) for u in known[str(cmid)]]
        await self.s.ensure()
        resp = await self.s.send("GET", f"/mod/resource/view.php?id={cmid}&redirect=1", follow=False)
        target = resp.headers.get("location", "")
        urls = [target] if "pluginfile.php" in target else []
        if not urls and resp.status_code == 200:
            soup = BeautifulSoup(resp.text, "html.parser")
            urls = [n.get("href") or n.get("src") or n.get("data") for n in
                    soup.select('#region-main [href*="pluginfile.php"], #region-main [src*="pluginfile.php"], #region-main object[data*="pluginfile.php"]')]
        urls = list(dict.fromkeys(u for u in urls if u))
        if urls:
            known[str(cmid)] = urls
            self.s.save()
        return [_file_entry(u) for u in urls]

    async def folder_files(self, cmid: int, node: Any) -> list[dict[str, Any]]:
        links = node.select('a[href*="pluginfile.php"]') if node is not None else []
        if not links and RESOLVE_FILES.get():
            soup = await self.s.html(f"/mod/folder/view.php?id={cmid}")
            links = soup.select('#region-main a[href*="/mod_folder/"]')
        return [_file_entry(a["href"]) for a in links]

    async def ws_core_course_get_contents(self, courseid: int, **_: Any) -> list[dict[str, Any]]:
        state = await self.state(int(courseid))
        soup = await self.s.html(f"/course/view.php?id={int(courseid)}")
        modules = {str(m["id"]): m for m in state.get("cm") or []}
        sections = []
        for sec in state.get("section") or []:
            out = {"id": int(sec["id"]), "section": int(sec.get("number") or sec.get("section") or 0),
                   "name": sec.get("title") or "", "modules": []}
            for cmid in sec.get("cmlist") or []:
                cm = modules.get(str(cmid))
                if cm is None:
                    continue
                node = soup.find(id=f"module-{cmid}")
                desc = node.select_one(".activity-description, .activity-altcontent") if node is not None else None
                dates = parse_dates(node)
                kind = cm.get("module") or "?"
                files: list[dict[str, Any]] = []
                if cm.get("uservisible", True):
                    if kind == "resource" and RESOLVE_FILES.get():
                        files = await self.resource_files(int(cmid))
                    elif kind == "folder":
                        files = await self.folder_files(int(cmid), node)
                description = desc.decode_contents() if desc is not None else ""
                for label, value, stamp in dates:
                    if not stamp:  # unparsed date: keep it visible as text
                        description += f"<p>{label}: {value}</p>"
                out["modules"].append(
                    {"id": int(cmid), "instance": int(cmid), "name": cm.get("name") or "", "modname": kind,
                     "url": cm.get("url") or "", "uservisible": bool(cm.get("uservisible", True)),
                     "visible": 1 if cm.get("visible", True) else 0, "description": description,
                     "dates": [{"label": label, "timestamp": stamp} for label, _, stamp in dates if stamp],
                     "contents": files}
                )
            sections.append(out)
        return sections

    async def ws_core_calendar_get_calendar_events(
        self, events: dict[str, Any] | None = None, options: dict[str, Any] | None = None, **_: Any
    ) -> dict[str, Any]:
        """The plain event list is closed; the calendar page's monthly view is not. At most 4 months per call."""
        zone = ZoneInfo(os.environ.get("MOODLE_TIMEZONE", "Asia/Gaza"))
        now = int(time.time())
        start = int((options or {}).get("timestart") or now)
        end = int((options or {}).get("timeend") or now + 60 * 86400)
        if end - start > 120 * 86400:
            start, end = max(start, now - 30 * 86400), min(end, now + 90 * 86400)
        wanted = {int(c) for c in (events or {}).get("courseids") or []}
        first = datetime.fromtimestamp(start, zone)
        last = datetime.fromtimestamp(max(start, end - 1), zone)
        found: dict[int, dict[str, Any]] = {}
        year, month = first.year, first.month
        while (year, month) <= (last.year, last.month):
            view = await self.s.ajax("core_calendar_get_calendar_monthly_view",
                                     {"year": year, "month": month, "courseid": 1, "categoryid": 0,
                                      "includenavigation": False, "mini": False})
            for week in view.get("weeks") or []:
                for day in week.get("days") or []:
                    for e in day.get("events") or []:
                        cid = int((e.get("course") or {}).get("id") or 0)
                        stamp = int(e.get("timestart") or 0)
                        if start <= stamp < end and (cid <= 1 or not wanted or cid in wanted):
                            found[int(e["id"])] = {**e, "courseid": cid if cid > 1 else 0}
            year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        return {"events": list(found.values())}

    async def ws_core_course_get_course_module(self, cmid: int, **_: Any) -> dict[str, Any]:
        for course in await self.ws_core_enrol_get_users_courses():
            state = await self.state(int(course["id"]))
            for cm in state.get("cm") or []:
                if int(cm["id"]) == int(cmid):
                    return {"cm": {"id": int(cmid), "course": int(course["id"]), "modname": cm.get("module"),
                                   "name": cm.get("name"), "instance": int(cmid), "sectionnum": cm.get("sectionnumber")}}
        raise SessionError(f"activity {cmid} was not found in your courses", "invalidrecord")

    async def ws_mod_forum_get_forums_by_courses(self, courseids: list[int] | None = None, **_: Any) -> list[dict[str, Any]]:
        out = []
        for cid in courseids or []:
            state = await self.state(int(cid))
            forums = [m for m in state.get("cm") or [] if m.get("module") == "forum" and m.get("uservisible", True)]
            first = next((m for m in forums if int(m.get("sectionnumber") or 0) == 0), None)
            for m in forums:
                out.append({"id": int(m["id"]), "cmid": int(m["id"]), "course": int(cid), "name": m.get("name"),
                            "type": "news" if m is first else "general", "intro": ""})
        return out

    async def ws_mod_forum_get_forum_discussions(self, forumid: int, page: int = 0, perpage: int = 25, **_: Any) -> dict[str, Any]:
        soup = await self.s.html(f"/mod/forum/view.php?id={int(forumid)}&p={max(0, int(page))}")
        found = parse_discussions(soup)[: int(perpage)]
        seen = self.s.state.setdefault("discussions", {})
        known_forum = f"f{forumid}" in seen
        texts = self.s.state.setdefault("posts", {})
        fetched = 0
        for d in found:
            key = str(d["id"])
            if not d["created"]:  # no machine-readable date: date it from the first time we saw it
                d["created"] = d["timemodified"] = seen.get(key) or (int(time.time()) if known_forum else 1)
            seen.setdefault(key, d["created"])
            if key not in texts and fetched < 3:
                fetched += 1
                try:
                    res = await self.call("mod_forum_get_discussion_posts",
                                          {"discussionid": d["id"], "sortby": "created", "sortdirection": "ASC"})
                    texts[key] = (res.get("posts") or [{}])[0].get("message", "")
                except SessionError:
                    pass
            d["message"] = texts.get(key, "")
        seen[f"f{forumid}"] = 1
        self.s.save()
        return {"discussions": found}

    async def ws_gradereport_user_get_grade_items(self, courseid: int, userid: int = 0, **_: Any) -> dict[str, Any]:
        soup = await self.s.html(f"/grade/report/user/index.php?id={int(courseid)}")
        items = parse_grade_table(soup)
        memory = self.s.state.setdefault("grades", {})
        before = memory.get(str(courseid))
        now: dict[str, list[Any]] = {}
        for item in items:
            key = f"{item['cmid']}|{item['itemname']}"
            old = (before or {}).get(key)
            if old and old[0] == item["gradeformatted"]:
                stamp = old[1]
            else:  # the page has no grading date: use the moment the change was first seen
                stamp = int(time.time()) if before is not None and item["graderaw"] is not None else 0
            item["gradedategraded"] = stamp
            now[key] = [item["gradeformatted"], stamp]
        if items:
            memory[str(courseid)] = now
            self.s.save()
        return {"usergrades": [{"courseid": int(courseid), "gradeitems": items}]}

    async def ws_gradereport_overview_get_course_grades(self, **_: Any) -> dict[str, Any]:
        return {"grades": parse_overview(await self.s.html("/grade/report/overview/index.php"))}


# ------------------------------------------------------------------ plug into moodle_mcp


def install() -> MoodleSession:
    """Replace moodle_mcp's token client with the web-session one. Call once, before any tool runs."""
    load_env_file()
    from moodle_mcp import web as lib_web
    from moodle_mcp.app import app
    from moodle_mcp.client import MoodleClient, MoodleError, flatten_params
    from moodle_mcp.config import Settings, normalize_site_url
    from moodle_mcp.courses import CourseIndex
    from moodle_mcp.tools import activity

    base = normalize_site_url(os.environ.get("MOODLE_URL", "https://moodle.alazhar.edu.ps"))
    settings = Settings(site_url=base, token="web-session", private_token="web-session",
                        timezone=os.environ.get("MOODLE_TIMEZONE", "Asia/Gaza"))
    app.configure(settings)
    session = MoodleSession(base, settings.state_dir)
    backend = MoodleWeb(session)

    class SessionClient(MoodleClient):
        async def call(self, function: str, *, ttl: float | None = None, **params: Any) -> Any:
            async def fetch() -> Any:
                try:
                    return await backend.call(function, params)
                except SessionError as exc:
                    raise MoodleError(exc.message, exc.code, function) from exc

            self._ensure_http()
            if ttl == 0:
                return await fetch()
            key = (function, RESOLVE_FILES.get(), tuple(sorted(flatten_params(params).items())))
            return await self.cache.get_or_fetch(key, 300.0 if ttl is None else ttl, fetch)

        async def batch(self, calls: list[tuple[str, dict[str, Any]]], ttl: float | None = None) -> list[Any]:
            return [await self.try_call(fn, ttl=ttl, **params) for fn, params in calls]

        def _ensure_http(self) -> httpx.AsyncClient:
            http = super()._ensure_http()
            http.cookies.clear()
            if session.cookie:
                http.cookies.set("MoodleSession", session.cookie, domain=session.host, path="/")
            return http

        def authed_file_url(self, url: str) -> str:
            return self.to_site_url(url.replace("/webservice/pluginfile.php", "/pluginfile.php"))

        async def download(self, url: str, dest: Path, max_bytes: int | None = None) -> int:
            await session.ensure()
            return await super().download(url, dest, max_bytes)

        async def get_text(self, url: str) -> str:
            await session.ensure()
            return await super().get_text(url)

    class SessionWeb(lib_web.WebSession):
        async def ensure(self) -> None:
            await session.ensure()

        async def fetch_html(self, url: str) -> tuple[str, str]:
            if not self.client.is_site_url(url) or not lib_web.is_safe_page_url(url):
                raise lib_web.WebSessionError("Only read-only pages of your Moodle site can be opened.", "unsafeurl")
            url = self.client.to_site_url(url)
            if "/mod/url/view.php" in url:
                url += "&forceview=1"
            try:
                resp = await session.page(url)
            except SessionError as exc:
                raise lib_web.WebSessionError(exc.message, exc.code) from exc
            if "html" not in resp.headers.get("content-type", ""):
                return str(resp.url), "<main>This activity is a file; use list_files / read_file.</main>"
            return str(resp.url), resp.text

    app._client = SessionClient(settings)
    app._courses = CourseIndex(app._client)
    app._web = SessionWeb(app._client, app.state)
    activity.HANDLERS.clear()  # every activity type is described from its own page
    return session
