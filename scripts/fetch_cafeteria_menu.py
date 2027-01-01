#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
유한대학교 구내식당 주간 식단표 수집기 — cafeteria-menu.json (menu-prep)

- 유한대 홈페이지 구내식당 페이지의 주간 식단표(정적 HTML)를 낮은 빈도(GET 2회/실행)로 읽어
  정적 `cafeteria-menu.json` 을 만든다. 외부 API·LLM 없음.
  · 교직원식당: https://www.yuhan.ac.kr/diet/weekMenu.do?menu_idx=3180&dietType=1
  · 학생식당  : https://www.yuhan.ac.kr/diet/weekMenu.do?menu_idx=3180&dietType=2
- 페이지에 식단표 HTML 표가 있으면 날짜별 점심/석식/특식으로 구조화한다.
  · `준비중입니다.` 처럼 표 없이 안내 문구만 있으면 status="preparing" + 원문 문구(message) 보존.
  · 표 대신 이미지(<img>)가 올라온 경우 status="image" + imageUrls 보존(앱은 링크/이미지 안내로 폴백).
- 안전망: HTTP 403/429, timeout, 구조 변경(표·안내문구·이미지 모두 없음)이면 **기존 JSON 을 덮어쓰지 않고**
  last-good 을 유지한 채 종료코드≠0 으로 끝난다(GitHub Actions 실패 알림 → 앱은 마지막 정상본 사용).
- `contentHash` 로 내용 동일 여부 판단. `--skip-if-unchanged`, `--daily-touch` 지원.
- 원자적 교체(tempfile + os.replace).

의존성: Python 3.9+ 표준 라이브러리만 사용.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

SCHEMA_VERSION = "1.0.0"
KST = dt.timezone(dt.timedelta(hours=9))
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_FETCH = 2
EXIT_STRUCTURE = 3
EXIT_SAFETY = 4

DEFAULT_USER_AGENT = "YuhanMenuCollector/1.0"
DEFAULT_DELAY = 0.5
DEFAULT_TIMEOUT = 20

BASE_URL = "https://www.yuhan.ac.kr/diet/weekMenu.do?menu_idx=3180"
RESTAURANTS = [
    # (key, dietType, 표시 이름, 요청 URL)
    ("student", 2, "학생식당", BASE_URL + "&dietType=2"),
    ("staff", 1, "교직원식당", BASE_URL + "&dietType=1"),
]
PAGE_URL = "https://www.yuhan.ac.kr/ibuilder.do?menu_idx=3180"

# 서비스·제품 브랜드명(도우미 이름 등)은 UA 에 넣지 않는다. 금지어를 코드에 그대로 남기지 않도록 문자 클래스로 적는다.
_FORBIDDEN_UA = re.compile(r"p[i]ckle", re.IGNORECASE)

WEEKDAYS = "월화수목금토일"
DAY_LABEL_RE = re.compile(r"^(\d{1,2})일\s*\(([월화수목금토일])\)$")
PERIOD_RE = re.compile(r"(\d{4}-\d{2}-\d{2})\s*~\s*(\d{4}-\d{2}-\d{2})")
POSTED_RE = re.compile(r"등록일\s*:?\s*(\d{4}-\d{2}-\d{2})")
PREPARING_RE = re.compile(r"(준비\s*중[^.\n]{0,30}\.?)")

MEAL_FIELD = {
    "점심": "lunch",
    "중식": "lunch",
    "석식": "dinner",
    "특식": "special",
    "조식": "breakfast",
}


# ──────────────────────────────────────────────
# 오류 타입 (모두 "기존 JSON 유지" 로 이어짐)
# ──────────────────────────────────────────────
class MenuError(Exception):
    exit_code = EXIT_SAFETY


class FetchError(MenuError):
    exit_code = EXIT_FETCH


class BlockedError(FetchError):
    """403 / 429 — 우회하지 않고 즉시 중단."""


class StructureError(MenuError):
    exit_code = EXIT_STRUCTURE


class ConfigError(MenuError):
    exit_code = EXIT_USAGE


# ──────────────────────────────────────────────
# 작은 유틸
# ──────────────────────────────────────────────
def collapse_ws(s: str) -> str:
    return re.sub(r"[\s\u00a0\u3000]+", " ", s or "").strip()


def now_kst(override: str | None = None) -> dt.datetime:
    if override:
        v = override.strip()
        if v.endswith("Z"):
            v = v[:-1] + "+00:00"
        d = dt.datetime.fromisoformat(v)
        if d.tzinfo is None:
            d = d.replace(tzinfo=KST)
        return d.astimezone(KST)
    return dt.datetime.now(KST)


def parse_iso_date(s: str | None) -> dt.date | None:
    if not s:
        return None
    try:
        return dt.date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


# ──────────────────────────────────────────────
# 1) HTTP 가져오기 (순차·저빈도·식별 UA·차단 시 중단)
# ──────────────────────────────────────────────
def http_get(url: str, user_agent: str, timeout: int) -> str:
    if _FORBIDDEN_UA.search(user_agent or ""):
        raise ConfigError("User-Agent 에 서비스·제품 브랜드명(도우미 이름 등)은 넣지 않는다. 식별 가능한 UA 를 쓰세요.")
    req = urllib.request.Request(url, headers={
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
        "Accept-Language": "ko-KR,ko;q=0.9",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            charset = resp.headers.get_content_charset() or "utf-8"
            raw = resp.read()
    except urllib.error.HTTPError as e:
        retry_after = e.headers.get("Retry-After") if e.headers else None
        if e.code in (403, 429):
            raise BlockedError(
                f"HTTP {e.code} 차단 응답 — 우회하지 않고 중단합니다. url={url}"
                + (f", Retry-After={retry_after}" if retry_after else "")
            ) from e
        raise FetchError(f"HTTP {e.code} 응답. url={url}") from e
    except urllib.error.URLError as e:
        raise FetchError(f"네트워크 오류: {e.reason}. url={url}") from e
    except TimeoutError as e:
        raise FetchError(f"응답 시간 초과({timeout}s). url={url}") from e
    if status != 200:
        raise FetchError(f"HTTP {status} 응답. url={url}")
    if not raw or len(raw) < 500:
        raise StructureError(f"응답 본문이 비정상적으로 짧습니다({len(raw)} bytes). url={url}")
    try:
        return raw.decode(charset, errors="strict")
    except (LookupError, UnicodeDecodeError):
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode("cp949", errors="replace")


# ──────────────────────────────────────────────
# 2) HTML 파싱 (표준 라이브러리 HTMLParser)
# ──────────────────────────────────────────────
def extract_contents_section(html_text: str) -> str:
    """`<section class="contents"> ... </section>` 안쪽만 잘라 낸다(중첩 section 균형 계산)."""
    m = re.search(r'<section[^>]*class="[^"]*\bcontents\b[^"]*"[^>]*>', html_text, re.I)
    if not m:
        raise StructureError("본문 영역(<section class=\"contents\">)을 찾지 못했습니다 — 페이지 구조 변경 의심.")
    start = m.end()
    depth = 1
    pos = start
    tag_re = re.compile(r"<(/?)section\b[^>]*>", re.I)
    for t in tag_re.finditer(html_text, start):
        depth += -1 if t.group(1) == "/" else 1
        if depth == 0:
            pos = t.start()
            break
    else:
        pos = len(html_text)
    return html_text[start:pos]


class DietPageParser(HTMLParser):
    """본문 영역 안의 제목·표·이미지·안내문구를 모은다."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self.all_text_parts: list[str] = []
        self.tables: list[dict] = []
        self.img_srcs: list[str] = []
        self._in_title = 0
        self._table: dict | None = None
        self._row: list[dict] | None = None
        self._cell: dict | None = None

    # 시작 태그
    def handle_starttag(self, tag: str, attrs) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        tag = tag.lower()
        if tag == "h3" and "title" in (a.get("class") or "").split():
            self._in_title += 1
        elif tag == "table":
            self._table = {"rows": []}
        elif tag == "tr" and self._table is not None:
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = {"tag": tag, "text": [], "class": a.get("class", ""),
                          "rowspan": a.get("rowspan", ""), "colspan": a.get("colspan", "")}
        elif tag == "br" and self._cell is not None:
            self._cell["text"].append("\n")
        elif tag == "img":
            src = (a.get("src") or "").strip()
            if src and not src.lower().startswith("data:"):
                self.img_srcs.append(src)

    # 끝 태그
    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "h3" and self._in_title:
            self._in_title -= 1
        elif tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append(self._cell)
            self._cell = None
        elif tag == "tr" and self._row is not None and self._table is not None:
            self._table["rows"].append(self._row)
            self._row = None
        elif tag == "table" and self._table is not None:
            self.tables.append(self._table)
            self._table = None

    # 텍스트
    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
        if self._cell is not None:
            self._cell["text"].append(data)
        self.all_text_parts.append(data)


def split_items(raw: str) -> list[str]:
    """셀 원문(줄바꿈으로 구분된 메뉴들) → 메뉴 문자열 목록."""
    out: list[str] = []
    for line in re.split(r"[\r\n]+", raw or ""):
        s = line.replace("\xa0", " ").strip()
        if not s:
            continue
        s = collapse_ws(s)
        if not s or s == "&nbsp;":
            continue
        out.append(s)
    return out


def assign_day_dates(days: list[dict], period_start: dt.date | None, posted: dt.date | None) -> None:
    """`28일 (월)` 같은 라벨을 급식기간 시작일(없으면 등록일) 기준으로 실제 날짜로 바꾼다."""
    cursor = period_start or posted
    for d in days:
        m = DAY_LABEL_RE.match(d.get("label") or "")
        if not m or cursor is None:
            continue
        day_num = int(m.group(1))
        wd = m.group(2)
        wd_idx = WEEKDAYS.index(wd)  # 월=0 … 일=6
        probe = cursor
        found = None
        for _ in range(400):
            if probe.day == day_num and probe.weekday() == wd_idx:
                found = probe
                break
            probe += dt.timedelta(days=1)
        if found is None:
            for _ in range(400):
                if probe.day == day_num:
                    found = probe
                    break
                probe += dt.timedelta(days=1)
        if found is not None:
            d["date"] = found.isoformat()
            cursor = found + dt.timedelta(days=1)


def _cell_text(c: dict) -> str:
    return "".join(c.get("text") or [])


def parse_info_table(rows: list[list[dict]]) -> tuple[str | None, str | None, str, list[dict]]:
    """상단 안내 표(급식기간·급식시간·가격) → (periodStart, periodEnd, hours, prices)."""
    period_start = period_end = None
    hours = ""
    prices: list[dict] = []
    for row in rows:
        cells = [collapse_ws(_cell_text(c)) for c in row]
        joined = " ".join(c for c in cells if c)
        pm = PERIOD_RE.search(joined)
        if pm and period_start is None:
            period_start, period_end = pm.group(1), pm.group(2)
        if cells and cells[0].startswith("급식시간"):
            val = " ".join(c for c in cells[1:] if c).strip()
            hours = collapse_ws(val)
        elif cells and cells[0].startswith("가격"):
            rest = [c for c in cells[1:] if c]
            if rest:
                label = rest[0]
                value = " ".join(rest[1:]).replace("원", "").strip()
                if value:   # 값이 비어 있으면('원'만 있으면) 가격 행을 넣지 않음
                    prices.append({"label": label, "value": value})
    return period_start, period_end, hours, prices


def parse_meal_table(rows: list[list[dict]]) -> list[dict]:
    """주간 식단표: 날짜(rowspan) × 구분(점심/석식/특식) × 내용."""
    days: list[dict] = []
    cur: dict | None = None
    parsed_any = False
    for row in rows:
        cells = [collapse_ws(_cell_text(c)) for c in row]
        if not cells or all(not c for c in cells):
            continue
        # 헤더 행(날짜/구분/내용)은 건너뜀
        if cells[0] in ("날짜",) or (len(cells) >= 2 and cells[1] == "구분"):
            continue
        m = DAY_LABEL_RE.match(cells[0]) if cells else None
        if m and len(cells) >= 3:
            cur = {
                "date": None,
                "label": cells[0],
                "weekday": m.group(2),
                "lunch": [], "dinner": [], "special": [],
            }
            days.append(cur)
            meal_label, content_raw = cells[1], _cell_text(row[2])
            parsed_any = True
        elif cur is not None and len(cells) >= 2 and cells[0] and not m:
            meal_label, content_raw = cells[0], _cell_text(row[-1])
            parsed_any = True
        else:
            continue
        items = split_items(content_raw)
        field = MEAL_FIELD.get(meal_label)
        if field == "breakfast":
            cur.setdefault("breakfast", []).extend(items)
        elif field:
            cur[field].extend(items)
        else:
            # 알 수 없는 구분(예: '특식A')은 others 에 원문 라벨 그대로 보존
            cur.setdefault("others", []).append({"label": meal_label, "items": items})
    if not parsed_any:
        return []
    return days


def parse_diet_html(html_text: str, key: str, diet_type: int, name: str, url: str) -> dict:
    section = extract_contents_section(html_text)
    p = DietPageParser()
    p.feed(section)
    p.close()

    title = collapse_ws("".join(p.title_parts))
    if not title or not any(k in title for k in ("식단", "식당", "구내식당")):
        raise StructureError(f"[{key}] 식단표 제목을 찾지 못했습니다 — 페이지 구조 변경 의심(title='{title}').")

    all_text = collapse_ws(" ".join(p.all_text_parts))
    pm = POSTED_RE.search(all_text)
    posted = parse_iso_date(pm.group(1)) if pm else None

    info_period_start = info_period_end = None
    hours = ""
    prices: list[dict] = []
    days: list[dict] = []
    meal_table_found = False

    for tbl in p.tables:
        rows = tbl.get("rows") or []
        flat = " ".join(collapse_ws(_cell_text(c)) for r in rows for c in r)
        is_info = ("급식기간" in flat) or ("급식시간" in flat)
        is_meal = any(
            r and collapse_ws(_cell_text(r[0])) == "날짜" for r in rows
        ) or any(
            r and DAY_LABEL_RE.match(collapse_ws(_cell_text(r[0]))) for r in rows
        )
        if is_meal and not is_info:
            meal_table_found = True
            days = parse_meal_table(rows)
        elif is_info:
            ps, pe, hrs, prs = parse_info_table(rows)
            info_period_start = info_period_start or ps
            info_period_end = info_period_end or pe
            if hrs:
                hours = hrs
            prices.extend(prs)

    if meal_table_found and not days:
        raise StructureError(f"[{key}] 식단표 표는 있으나 날짜/구분/내용 행을 해석하지 못했습니다 — 표 구조 변경 의심.")

    period_start = parse_iso_date(info_period_start)
    period_end = parse_iso_date(info_period_end)
    assign_day_dates(days, period_start, posted)

    image_urls = [urllib.parse.urljoin(url, s) for s in p.img_srcs if s]
    has_items = any(
        any(d.get(f) for f in ("lunch", "dinner", "special", "breakfast"))
        or any((o.get("items") for o in d.get("others", [])))
        for d in days
    )

    message = ""
    prep_m = PREPARING_RE.search(all_text)
    if prep_m:
        message = collapse_ws(prep_m.group(1))

    if days and (has_items or not message):
        status = "ok"
    elif message:
        status = "preparing"
    elif image_urls:
        status = "image"
    else:
        raise StructureError(
            f"[{key}] 식단표·준비중 안내·이미지 어느 것도 찾지 못했습니다 — 페이지 구조 변경 의심."
        )

    if status == "preparing":
        # 준비중일 때는 등록일·기간이 비어 있는 것이 보통이지만, 있으면 그대로 보존
        days = []
    if status == "image":
        days = []

    return {
        "key": key,
        "dietType": diet_type,
        "name": name,
        "title": title,
        "url": url,
        "status": status,
        "message": message,
        "postedDate": posted.isoformat() if posted else None,
        "periodStart": period_start.isoformat() if period_start else None,
        "periodEnd": period_end.isoformat() if period_end else None,
        "hours": hours,
        "prices": prices,
        "imageUrls": image_urls,
        "days": days,
    }


# ──────────────────────────────────────────────
# 3) 문서 조립·해시·저장
# ──────────────────────────────────────────────
def content_hash(restaurants: dict) -> str:
    payload = json.dumps(restaurants, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_document(restaurants: dict, now: dt.datetime) -> dict:
    return {
        "schemaVersion": SCHEMA_VERSION,
        "generatedAt": now.isoformat(timespec="seconds"),
        "contentHash": content_hash(restaurants),
        "source": {
            "site": "유한대학교 홈페이지",
            "page": PAGE_URL,
            "collector": "scripts/fetch_cafeteria_menu.py (GitHub Actions 저빈도 수집)",
            "note": "정적 주간 식단표 HTML을 구조화한 참고용 데이터입니다. 원문이 바뀌면 지연될 수 있으니 원문 링크도 함께 제공합니다.",
        },
        "restaurants": restaurants,
    }


def load_existing(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def atomic_write_json(path: str, doc: dict) -> None:
    out_dir = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(out_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".cafeteria-menu.", suffix=".tmp", dir=out_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o644)
        except OSError:
            pass
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def summarize_restaurant(r: dict) -> str:
    if r["status"] == "ok":
        return f"{r['name']} status=ok days={len(r['days'])} 기간={r.get('periodStart')}~{r.get('periodEnd')} 등록일={r.get('postedDate')}"
    if r["status"] == "preparing":
        return f"{r['name']} status=preparing 문구='{r.get('message')}'"
    return f"{r['name']} status={r['status']} images={len(r.get('imageUrls') or [])}"


# ──────────────────────────────────────────────
# 4) 실행
# ──────────────────────────────────────────────
def fetch_pages(args) -> dict[str, str]:
    """key → HTML 문자열. --html-dir 이면 로컬 파일(staff.html/student.html) 사용."""
    pages: dict[str, str] = {}
    for idx, (key, _diet, _name, url) in enumerate(RESTAURANTS):
        if args.html_dir:
            fp = os.path.join(args.html_dir, f"{key}.html")
            if not os.path.exists(fp):
                raise StructureError(f"로컬 HTML 파일이 없습니다: {fp}")
            with open(fp, encoding="utf-8", errors="replace") as f:
                pages[key] = f.read()
            continue
        if idx > 0 and args.delay > 0:
            time.sleep(args.delay)   # 요청 간 0.5초 간격 (저빈도)
        pages[key] = http_get(url, args.user_agent, args.timeout)
    return pages


def run(args) -> int:
    now = now_kst(args.now)
    pages = fetch_pages(args)
    restaurants = {}
    for key, diet_type, name, url in RESTAURANTS:
        restaurants[key] = parse_diet_html(pages[key], key, diet_type, name, url)

    doc = build_document(restaurants, now)
    existing = load_existing(args.output)
    same_hash = bool(existing and existing.get("contentHash") == doc["contentHash"])
    exists = os.path.exists(args.output)

    if exists and existing and same_hash:
        if args.skip_if_unchanged and not args.daily_touch:
            print(f"[cafeteria-menu] 변경 없음 — 기존 파일 유지: {args.output} (hash={doc['contentHash'][:19]}…)")
            return EXIT_OK
        if args.daily_touch:
            old_day = None
            try:
                old_day = now_kst(existing.get("generatedAt")).date()
            except Exception:
                old_day = None
            if old_day == now.date():
                print(f"[cafeteria-menu] 변경 없음 · 오늘(KST) 이미 갱신됨 — 기존 파일 유지: {args.output} (hash={doc['contentHash'][:19]}…)")
                return EXIT_OK

    atomic_write_json(args.output, doc)
    for key, _dt_, _n, _u in RESTAURANTS:
        print(f"[cafeteria-menu] {summarize_restaurant(restaurants[key])}")
    print(f"[cafeteria-menu] OK — {args.output} (hash={doc['contentHash'][:19]}…, generatedAt={doc['generatedAt']})")
    return EXIT_OK


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="유한대 구내식당 주간 식단표 수집기 (cafeteria-menu.json)")
    ap.add_argument("--output", default=os.path.normpath(os.path.join(SCRIPT_DIR, "..", "cafeteria-menu.json")),
                    help="출력 JSON (기본: 저장소 루트 cafeteria-menu.json — index.html 과 같은 배포 경로)")
    ap.add_argument("--html-dir", default=None, help="네트워크 대신 로컬 staff.html / student.html 사용(테스트용)")
    ap.add_argument("--skip-if-unchanged", action="store_true", help="contentHash 가 같으면 파일을 다시 쓰지 않음")
    ap.add_argument("--daily-touch", action="store_true",
                    help="내용이 같아도 KST 날짜가 바뀌면 generatedAt 만 갱신(하루 1회). 내용이 다르면 항상 기록")
    ap.add_argument("--delay", type=float, default=DEFAULT_DELAY, help="두 요청 사이 대기 초(기본 0.5)")
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help="요청 타임아웃 초(기본 20)")
    ap.add_argument("--user-agent", default=DEFAULT_USER_AGENT, help="식별 가능한 User-Agent")
    ap.add_argument("--now", default=None, help="기준 시각 ISO8601 (테스트용, 예: 2027-01-01T16:30:00+09:00)")
    return ap


def main(argv=None) -> int:
    args = build_arg_parser().parse_args(argv)
    try:
        return run(args)
    except MenuError as e:
        print(f"[cafeteria-menu] ERROR ({type(e).__name__}, exit {e.exit_code}): {e}", file=sys.stderr)
        print("[cafeteria-menu] 기존 cafeteria-menu.json 은 변경하지 않았습니다(last-good 유지).", file=sys.stderr)
        return e.exit_code
    except Exception as e:  # noqa: BLE001
        print(f"[cafeteria-menu] ERROR (예상치 못한 오류): {type(e).__name__}: {e}", file=sys.stderr)
        print("[cafeteria-menu] 기존 cafeteria-menu.json 은 변경하지 않았습니다(last-good 유지).", file=sys.stderr)
        return EXIT_SAFETY


if __name__ == "__main__":
    sys.exit(main())
