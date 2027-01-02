#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
유한대학교 홈페이지 공지사항(menu_idx=3160) 수집기 — notices-mvp (로컬 MVP 초안)

- GitHub Actions(하루 2회)에서 실행해 정적 `official-notices.json` 을 만든다. 외부 API·LLM 없음.
- 목록 HTML(정적 표)만 읽고 본문·HWP 첨부는 파싱하지 않는다. 메타데이터(제목·분류·부서·등록일·
  원문 URL·첨부 여부·고정 여부)만 저장한다.
- 3단계 필터(`notice_filter.json`): layer1 분류 허용목록 → layer2 부서 차단/허용 → layer3 제목 제외어.
  수동 예외(force_include_ids / force_exclude_ids)가 항상 최우선.
- 안전망: HTTP 403/429, 구조 변경, 날짜 파싱 실패 과다, 포함 건수 급감이면 **기존 JSON 을 덮어쓰지 않고**
  진단 메시지를 출력한 뒤 종료코드≠0 으로 끝난다(GitHub Actions 실패 알림).
- `--report` 로 포함/제외 사유를 모두 적은 감사 보고서(Markdown)를 만든다.
- `--skip-if-unchanged` 로 내용(contentHash)이 같으면 파일을 다시 쓰지 않는다.
- `--overrides-url`(또는 환경변수 NOTICE_OVERRIDES_URL) / `--overrides-file` 로 관리자 오버라이드
  (수동 포함·수동 제외·강조·제목/분류 수정·부서/제목 규칙)를 받아 기준 설정 위에 합친다.
  주소가 없거나 받지 못해도 기준 설정으로 계속 진행하고 경고만 남긴다.
- `--candidates-output` 을 주면 이번 스캔 전체 행의 판정(자동/최종/사유/TTL)을 담은
  `notice-candidates.json` 을 함께 만든다(관리자 화면의 공지 관리용 · 학생 앱은 받지 않음).

의존성: Python 3.9+ 표준 라이브러리만 사용 (beautifulsoup 불필요).
"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import hashlib
import json
import os
import re
import sys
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
EXIT_CONFIG = 5

# 식별 가능한 UA 만 쓴다 — 개인 도우미 서비스명 등 브랜드 이름은 UA 에 넣지 않는다.
# (금지어를 코드에 그대로 남기지 않도록 문자 클래스로 적어 대소문자 무시 매칭한다)
_FORBIDDEN_UA = re.compile(r"p[i]ckle", re.IGNORECASE)


# ──────────────────────────────────────────────
# 오류 타입 (모두 "기존 JSON 유지" 로 이어짐)
# ──────────────────────────────────────────────
class NoticeError(Exception):
    exit_code = EXIT_SAFETY


class FetchError(NoticeError):
    exit_code = EXIT_FETCH


class BlockedError(FetchError):
    """403 / 429 — 우회하지 않고 즉시 중단."""


class StructureError(NoticeError):
    exit_code = EXIT_STRUCTURE


class SafetyError(NoticeError):
    exit_code = EXIT_SAFETY


class ConfigError(NoticeError):
    exit_code = EXIT_CONFIG


# ──────────────────────────────────────────────
# 작은 유틸
# ──────────────────────────────────────────────
def collapse_ws(s: str) -> str:
    return re.sub(r"[\s\u00a0\u3000]+", " ", s or "").strip()


def norm_header(s: str) -> str:
    return re.sub(r"[\s\u00a0\u3000]+", "", s or "")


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


def parse_published(raw: str) -> dt.date | None:
    """`26.12.31`, `2026.12.31`, `2026-12-31` → date. 실패 시 None."""
    s = collapse_ws(raw)
    m = re.match(r"^(\d{2}|\d{4})[.\-/](\d{1,2})[.\-/](\d{1,2})", s)
    if not m:
        return None
    y = int(m.group(1))
    if y < 100:
        y += 2000
    try:
        return dt.date(y, int(m.group(2)), int(m.group(3)))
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
            ctype = resp.headers.get("Content-Type", "")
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
    # Content-Type 이 html 이지만 charset 이 EUC-KR 로 잘못 적힌 경우 대비: utf-8 우선 시도
    try:
        text = raw.decode(charset, errors="strict")
    except (LookupError, UnicodeDecodeError):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("cp949", errors="replace")
    return text


def page_url(cfg: dict, page: int) -> str:
    base = cfg["source"]["listUrl"]
    if page <= 1:
        return base
    param = cfg["source"].get("pageParam") or "pageIndex"
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}{param}={page}"


# ──────────────────────────────────────────────
# 2) HTML 표 파서 (stdlib html.parser)
# ──────────────────────────────────────────────
class BoardTableParser(HTMLParser):
    """공지게시판 `<div class="board_list"><table>` 의 thead 헤더와 tbody 행을 읽는다."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_thead = False
        self.in_tbody = False
        self.headers: list[str] = []
        self.rows: list[dict] = []
        self._th: list[str] | None = None
        self._row: dict | None = None
        self._cell: dict | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "thead":
            self.in_thead = True
        elif tag == "tbody":
            self.in_tbody = True
        elif tag == "th" and self.in_thead:
            self._th = []
        elif tag == "tr" and self.in_tbody:
            self._row = {"class": a.get("class") or "", "cells": []}
        elif tag == "td" and self._row is not None:
            self._cell = {"class": a.get("class") or "", "text": "", "hrefs": [], "img_alts": [], "img_srcs": []}
        elif self._cell is not None:
            if tag == "a":
                href = a.get("href")
                if href:
                    self._cell["hrefs"].append(href)
                if a.get("onclick"):
                    self._cell["hrefs"].append(a.get("onclick"))
            elif tag == "img":
                self._cell["img_alts"].append(a.get("alt") or "")
                self._cell["img_srcs"].append(a.get("src") or "")
            elif tag == "br":
                self._cell["text"] += " "

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag == "thead":
            self.in_thead = False
        elif tag == "tbody":
            self.in_tbody = False
        elif tag == "th" and self._th is not None:
            self.headers.append(norm_header("".join(self._th)))
            self._th = None
        elif tag == "td" and self._cell is not None and self._row is not None:
            self._cell["text"] = collapse_ws(self._cell["text"])
            self._row["cells"].append(self._cell)
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None

    def handle_data(self, data):
        if self._th is not None:
            self._th.append(data)
        elif self._cell is not None:
            self._cell["text"] += data


_FN_VIEW_RE = re.compile(
    r"fn_view\w*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]"
)
_TOTAL_RE = re.compile(r"총\s*<span[^>]*>\s*([\d,]+)\s*</span>")


def parse_list_html(html_text: str, cfg: dict) -> dict:
    """목록 HTML 한 페이지 → {headers, rows, errors, totalCount}. 구조가 다르면 StructureError."""
    parser = BoardTableParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception as e:  # noqa: BLE001 - 파서 내부 오류도 구조 이상으로 처리
        raise StructureError(f"HTML 파싱 중 오류: {e}") from e

    headers = parser.headers
    safety = cfg.get("safety", {})
    required = [norm_header(h) for h in safety.get("required_headers", ["번호", "분류", "제목", "부서", "등록일"])]
    if not headers:
        raise StructureError(
            "목록 표 헤더(thead th)를 찾지 못했습니다. 게시판 HTML 구조가 바뀐 것 같습니다."
        )
    missing = [h for h in required if h not in headers]
    if missing:
        raise StructureError(
            "필수 컬럼이 없습니다: " + ", ".join(missing) + " / 발견한 헤더: " + ", ".join(headers)
        )
    idx = {name: i for i, name in enumerate(headers)}
    tmpl = cfg["source"]["viewUrlTemplate"]

    rows: list[dict] = []
    errors: list[str] = []
    for ri, r in enumerate(parser.rows):
        cells = r["cells"]
        if len(cells) < len(headers):
            errors.append(f"row#{ri + 1}: 셀 수({len(cells)})가 헤더 수({len(headers)})보다 적음")
            continue
        try:
            num = cells[idx["번호"]]["text"] if "번호" in idx else ""
            category = cells[idx["분류"]]["text"]
            tcell = cells[idx["제목"]]
            title = tcell["text"]
            file_cell = cells[idx["파일"]] if "파일" in idx else None
            dept = cells[idx["부서"]]["text"] if "부서" in idx else ""
            date_raw = cells[idx["등록일"]]["text"]
            views = cells[idx["조회수"]]["text"] if "조회수" in idx else ""
        except (IndexError, KeyError) as e:
            errors.append(f"row#{ri + 1}: 셀 매핑 실패({e})")
            continue

        # 상세 링크: javascript:fn_view('BM...','BD...','') 우선, 없으면 href 의 view.do?query
        bbs = data = ""
        for href in tcell["hrefs"]:
            m = _FN_VIEW_RE.search(href)
            if m:
                bbs, data = m.group(1), m.group(2)
                break
        if not data:
            for href in tcell["hrefs"]:
                if "view.do" in href:
                    q = urllib.parse.parse_qs(urllib.parse.urlsplit(href).query)
                    bbs = (q.get("bbs_mst_idx") or [""])[0]
                    data = (q.get("data_idx") or [""])[0]
                    if data:
                        break
        if not data:
            errors.append(f"row#{ri + 1}: 상세 링크(data_idx)를 찾지 못함 — 제목={title[:40]!r}")
            continue

        num_cell = cells[idx["번호"]] if "번호" in idx else {"img_alts": []}
        is_notice_img = any(a.strip() == "공지" for a in num_cell.get("img_alts", []))
        pinned = ("cell_notice" in (r.get("class") or "")) or (num == "" and is_notice_img)

        has_attachment = False
        if file_cell is not None:
            for h in file_cell["hrefs"]:
                if re.search(r"downFile|fileDown", h, re.IGNORECASE):
                    has_attachment = True
            if any("첨부" in (a or "") for a in file_cell["img_alts"]):
                has_attachment = True

        pub = parse_published(date_raw)
        url = tmpl.format(bbs_mst_idx=bbs, data_idx=data)
        rows.append({
            "id": f"home-{data}",
            "source": "home",
            "bbsMstIdx": bbs,
            "dataIdx": data,
            "title": title,
            "category": category,
            "department": dept,
            "dateRaw": date_raw,
            "publishedAt": pub.isoformat() if pub else None,
            "publishedDate": pub,
            "url": url,
            "hasAttachment": has_attachment,
            "pinned": pinned,
            "views": int(re.sub(r"[^\d]", "", views) or 0) if views else 0,
        })

    m = _TOTAL_RE.search(html_text)
    total = int(m.group(1).replace(",", "")) if m else None
    if not rows and not errors:
        raise StructureError("목록 표(tbody)에 데이터 행이 없습니다 — 빈 응답이거나 게시판 구조가 바뀐 것 같습니다.")
    return {"headers": headers, "rows": rows, "errors": errors, "totalCount": total}


# ──────────────────────────────────────────────
# 3) 3단계 필터
# ──────────────────────────────────────────────
def _dept_tokens(dept: str) -> set[str]:
    s = collapse_ws(dept)
    toks = set()
    for part in re.split(r"[/·,>]+", s):
        p = re.sub(r"\s+", "", part)
        if p:
            toks.add(p)
    whole = re.sub(r"\s+", "", s)
    if whole:
        toks.add(whole)
    return toks


def dept_matches(dept: str, entries: list[str]) -> str | None:
    """부서 문자열이 목록 항목과 일치하면 그 항목을 반환. '교무처/학사지원팀' 같은 합친 값은 토큰 단위."""
    toks = _dept_tokens(dept)
    best = None
    for e in entries or []:
        e2 = re.sub(r"\s+", "", str(e))
        if not e2:
            continue
        if e2 in toks:
            return e2
        for t in toks:
            if e2 in t and (best is None or len(e2) > len(best)):
                best = e2
    return best


def compile_patterns(patterns: list[str], label: str) -> list[tuple[str, re.Pattern]]:
    out = []
    for p in patterns or []:
        try:
            out.append((p, re.compile(p, re.IGNORECASE)))
        except re.error as e:
            raise ConfigError(f"{label} 정규식 오류 {p!r}: {e}") from e
    return out


def evaluate_row(row: dict, cfg: dict, compiled: dict) -> dict:
    """행 하나를 필터에 걸어 포함/제외와 적용된 모든 규칙을 돌려준다(우선순위: override > L1 > L2 > L3)."""
    reasons: list[str] = []   # 제외 사유(전부 기록)
    matched: list[str] = []   # 참고용: 걸린 규칙 전부
    warnings: list[str] = []

    rid, did = row["id"], row["dataIdx"]
    force_inc = set(cfg.get("force_include_ids") or [])
    force_exc = set(cfg.get("force_exclude_ids") or [])

    if rid in force_inc or did in force_inc:
        matched.append("OVERRIDE_FORCE_INCLUDE")
        return {"included": True, "override": "include", "reasons": [], "matched": matched, "warnings": warnings}
    if rid in force_exc or did in force_exc:
        matched.append("OVERRIDE_FORCE_EXCLUDE")
        return {"included": False, "override": "exclude", "reasons": ["OVERRIDE_FORCE_EXCLUDE"], "matched": matched, "warnings": warnings}
    # 관리자 「강조·핀」 — 자동 규칙과 관계없이 포함하고 학생 화면 맨 위에 ⭐ 중요 로 보여 준다.
    # (관리자 화면의 4상태 토글은 한 글에 한 상태만 고르므로 강조는 포함을 겸한다. 수동 제외가 더 우선.)
    highlight_ids = set(cfg.get("highlight_ids") or [])
    if rid in highlight_ids or did in highlight_ids:
        matched.append("OVERRIDE_HIGHLIGHT")
        return {"included": True, "override": "highlight", "reasons": [], "matched": matched, "warnings": warnings}

    cat = collapse_ws(row.get("category", ""))
    dept = collapse_ws(row.get("department", ""))
    title = row.get("title", "")

    # layer 1 — 분류 허용목록
    allow_cats = list(cfg.get("layer1_category_allowlist") or [])
    if cat not in allow_cats:
        reasons.append(f"L1_CATEGORY_NOT_ALLOWED({cat or '빈값'})")
        matched.append("L1")

    # layer 3 먼저 판정(제목 제외어) — layer2 예외 판단에도 쓰임
    title_hit = None
    title_match_text = ""
    for raw, rx in compiled["title_block"]:
        m = rx.search(title)
        if m:
            title_hit = raw
            title_match_text = m.group(0)
            break
    title_allow_hit = None
    for raw, rx in compiled["title_allow"]:
        if rx.search(title):
            title_allow_hit = raw
            break

    # layer 2 — 부서 차단 + 허용목록
    dept_ok_for_allowlist = True
    blocked_by = dept_matches(dept, cfg.get("layer2_dept_blocklist") or [])
    if blocked_by:
        exempt = False
        if cat in (cfg.get("layer2_dept_block_exempt_categories") or []):
            title_exempt = any(re.search(p, title, re.IGNORECASE)
                               for p in (cfg.get("layer2_dept_block_exempt_title_patterns") or []))
            title_blocked = bool(title_hit) and not title_allow_hit
            if title_exempt and not title_blocked:
                exempt = True
        if exempt:
            warnings.append(f"L2_DEPT_BLOCK_EXEMPT({blocked_by})")
            dept_ok_for_allowlist = False   # 예외 허용된 부서는 allowlist 검토 대상에서 뺀다
        else:
            reasons.append(f"L2_DEPT_BLOCKED({blocked_by})")
            matched.append("L2_BLOCK")
            dept_ok_for_allowlist = False
    if dept_ok_for_allowlist:
        allow_depts = cfg.get("layer2_dept_allowlist") or []
        if allow_depts:
            hit = dept_matches(dept, allow_depts)
            if not hit:
                policy = cfg.get("layer2_unknown_dept_policy", "exclude_review_pending")
                if policy == "include":
                    warnings.append(f"L2_DEPT_NOT_ALLOWLISTED({dept or '빈값'})")
                else:
                    reasons.append(f"L2_DEPT_REVIEW_PENDING({dept or '빈값'})")
                    matched.append("L2_REVIEW")

    # layer 3 — 제목 제외어
    if title_hit:
        if title_allow_hit:
            warnings.append(f"L3_TITLE_ALLOW_EXCEPTION({title_allow_hit})")
        else:
            reasons.append(f'L3_TITLE_BLOCKED({title_hit} ▶ "{title_match_text}")')
            matched.append("L3")

    return {"included": len(reasons) == 0, "override": None, "reasons": reasons, "matched": matched, "warnings": warnings}


# ──────────────────────────────────────────────
# 3-b) 관리자 오버라이드 (GAS 시트 → 공개 JSON) · 후보 파일
# ──────────────────────────────────────────────
OVERRIDE_ID_RE = re.compile(r"^(?:home-)?BD\d{10}$")
OVERRIDE_LIST_KEYS = (
    "force_include_ids", "force_exclude_ids", "highlight_ids",
    "dept_allow_add", "dept_allow_remove", "dept_block_add", "dept_block_remove",
    "title_block_add", "title_block_remove", "title_allow_add", "title_allow_remove",
)
OVERRIDE_RULE_KEYS = OVERRIDE_LIST_KEYS[3:]
OVERRIDE_MAX_IDS = 200
OVERRIDE_MAX_RULES = 100
OVERRIDE_MAX_PATCHES = 200
OVERRIDE_PATCH_FIELDS = {"title": 200, "category": 60, "note": 200}


def normalize_override_id(raw) -> str:
    """`BD0000010365` / `home-BD0000010365` → `home-BD0000010365`. 형식이 아니면 빈 문자열."""
    s = collapse_ws(str(raw or ""))
    if re.fullmatch(r"BD\d{10}", s):
        s = "home-" + s
    return s if OVERRIDE_ID_RE.match(s) else ""


def normalize_overrides(raw) -> tuple[dict, list[str]]:
    """공개 JSON(또는 테스트용 파일) → 정규화된 오버라이드. 잘못된 값은 건너뛰고 warnings 에 남긴다."""
    warnings: list[str] = []
    ov: dict = {k: [] for k in OVERRIDE_LIST_KEYS}
    ov["patches"] = {}
    if not isinstance(raw, dict):
        return ov, ["OVERRIDES_NOT_OBJECT"]
    ov["updatedAt"] = str(raw.get("updatedAt") or "")

    for key in ("force_include_ids", "force_exclude_ids", "highlight_ids"):
        vals = raw.get(key) or []
        if not isinstance(vals, list):
            warnings.append(f"OVERRIDES_BAD_LIST({key})")
            continue
        for v in vals:
            nid = normalize_override_id(v)
            if not nid:
                warnings.append(f"OVERRIDES_BAD_ID({key}:{str(v)[:40]})")
                continue
            if nid in ov[key]:
                continue
            if len(ov[key]) >= OVERRIDE_MAX_IDS:
                warnings.append(f"OVERRIDES_TOO_MANY({key})")
                break
            ov[key].append(nid)

    patches_raw = raw.get("patches") or {}
    if isinstance(patches_raw, dict):
        for k, v in patches_raw.items():
            nid = normalize_override_id(k)
            if not nid or not isinstance(v, dict):
                warnings.append(f"OVERRIDES_BAD_PATCH({str(k)[:40]})")
                continue
            if len(ov["patches"]) >= OVERRIDE_MAX_PATCHES:
                warnings.append("OVERRIDES_TOO_MANY(patches)")
                break
            p: dict = {}
            for f, lim in OVERRIDE_PATCH_FIELDS.items():
                s = collapse_ws(str(v.get(f) or ""))
                if not s:
                    continue
                if len(s) > lim:
                    warnings.append(f"OVERRIDES_PATCH_TOO_LONG({nid}.{f})")
                    continue
                p[f] = s
            if p:
                ov["patches"][nid] = p
    elif patches_raw:
        warnings.append("OVERRIDES_BAD_PATCHES")

    for key in OVERRIDE_RULE_KEYS:
        vals = raw.get(key) or []
        if isinstance(vals, str):
            vals = [vals]
        if not isinstance(vals, list):
            warnings.append(f"OVERRIDES_BAD_LIST({key})")
            continue
        for v in vals:
            s = collapse_ws(str(v or ""))
            if not s:
                continue
            if len(s) > 120:
                warnings.append(f"OVERRIDES_RULE_TOO_LONG({key})")
                continue
            if key.startswith("title_"):
                try:
                    re.compile(s, re.IGNORECASE)
                except re.error as e:
                    warnings.append(f"OVERRIDES_BAD_REGEX({key}:{s[:40]}: {e})")
                    continue
            if s in ov[key]:
                continue
            if len(ov[key]) >= OVERRIDE_MAX_RULES:
                warnings.append(f"OVERRIDES_TOO_MANY({key})")
                break
            ov[key].append(s)
    return ov, warnings


def overrides_hash(ov: dict | None) -> str:
    """오버라이드 '내용'만으로 해시(updatedAt 제외). 저장만 하고 바꾼 게 없으면 해시가 그대로다."""
    if not ov:
        return ""
    content = {k: list(ov.get(k) or []) for k in OVERRIDE_LIST_KEYS}
    content["patches"] = ov.get("patches") or {}
    if not any(content[k] for k in OVERRIDE_LIST_KEYS) and not content["patches"]:
        return ""
    blob = json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()


def merge_config(base_cfg: dict, ov: dict | None) -> dict:
    """기준 notice_filter.json 위에 관리자 오버라이드를 합친 설정(사본)."""
    cfg = copy.deepcopy(base_cfg)
    if not ov:
        return cfg

    def merged(base_list, add_key, remove_key):
        removed = set(ov.get(remove_key) or [])
        out = [x for x in (base_list or []) if x not in removed]
        for x in (ov.get(add_key) or []):
            if x not in out:
                out.append(x)
        return out

    cfg["layer2_dept_allowlist"] = merged(cfg.get("layer2_dept_allowlist") or [], "dept_allow_add", "dept_allow_remove")
    cfg["layer2_dept_blocklist"] = merged(cfg.get("layer2_dept_blocklist") or [], "dept_block_add", "dept_block_remove")
    cfg["layer3_title_block_patterns"] = merged(cfg.get("layer3_title_block_patterns") or [], "title_block_add", "title_block_remove")
    cfg["layer3_title_allow_patterns"] = merged(cfg.get("layer3_title_allow_patterns") or [], "title_allow_add", "title_allow_remove")
    for key in ("force_include_ids", "force_exclude_ids"):
        out = list(cfg.get(key) or [])
        for x in (ov.get(key) or []):
            if x not in out:
                out.append(x)
        cfg[key] = out
    cfg["highlight_ids"] = list(ov.get("highlight_ids") or [])
    h = overrides_hash(ov)
    if h:
        cfg["configVersion"] = str(base_cfg.get("configVersion") or "") + "+ov." + h.split(":", 1)[1][:6]
    return cfg


def _overrides_http_get(url: str, user_agent: str, timeout: int) -> str:
    if _FORBIDDEN_UA.search(user_agent or ""):
        raise ConfigError("User-Agent 에 서비스·제품 브랜드명은 넣지 않는다. 식별 가능한 UA 를 쓰세요.")
    low = url.lower()
    if not (low.startswith("https://") or low.startswith("http://127.0.0.1") or low.startswith("http://localhost")):
        raise FetchError("오버라이드 주소는 https:// 만 허용합니다.")
    req = urllib.request.Request(url, headers={"User-Agent": user_agent, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read()
    except urllib.error.HTTPError as e:
        raise FetchError(f"HTTP {e.code}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise FetchError(f"네트워크 오류: {e}") from e
    if status != 200:
        raise FetchError(f"HTTP {status}")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as e:
        raise FetchError("응답이 UTF-8 이 아닙니다") from e


def load_overrides(args, cfg: dict) -> tuple[dict | None, list[str], str]:
    """--overrides-file / --overrides-url / 환경변수 NOTICE_OVERRIDES_URL → 정규화된 오버라이드.
    하나도 없으면 (None, [], '') → 기존과 완전히 같은 동작. 실패해도 기준 설정으로 계속하고 경고를 남긴다."""
    warnings: list[str] = []
    file_path = getattr(args, "overrides_file", None)
    url = (getattr(args, "overrides_url", None) or os.environ.get("NOTICE_OVERRIDES_URL") or "").strip()
    raw_text = None
    source = ""
    if file_path:
        source = f"file:{file_path}"
        try:
            with open(file_path, encoding="utf-8") as f:
                raw_text = f.read()
        except OSError as e:
            warnings.append(f"OVERRIDES_FETCH_FAILED({type(e).__name__}: {e})")
    elif url:
        source = "url"
        try:
            raw_text = _overrides_http_get(url, cfg["source"]["userAgent"], int(cfg["source"].get("timeoutSeconds", 25)))
        except (FetchError, ConfigError) as e:
            warnings.append(f"OVERRIDES_FETCH_FAILED({e})")
    if raw_text is None:
        return None, warnings, source
    try:
        raw = json.loads(raw_text)
    except json.JSONDecodeError as e:
        warnings.append(f"OVERRIDES_BAD_JSON({e})")
        return None, warnings, source
    if isinstance(raw, dict) and raw.get("result") == "fail":
        warnings.append(f"OVERRIDES_FETCH_FAILED(GAS 응답: {raw.get('code') or raw.get('message') or 'fail'})")
        return None, warnings, source
    ov, w = normalize_overrides(raw)
    warnings.extend(w)
    return ov, warnings, source


def apply_item_overrides(item: dict, orig_title: str, orig_category: str, patch: dict | None, highlight: bool) -> None:
    """항목 하나에 강조·제목/분류 수정 적용. 원본은 origTitle/origCategory 로 보존하고 edited=True 기록."""
    if highlight:
        item["highlight"] = True
    if patch:
        t = patch.get("title") or ""
        c = patch.get("category") or ""
        if t and t != orig_title:
            item["title"] = t
            item["origTitle"] = orig_title
            item["edited"] = True
        if c and c != orig_category:
            item["category"] = c
            item["origCategory"] = orig_category
            item["edited"] = True


def compute_ttl(published: dt.date, pinned: bool, today: dt.date, cfg: dict) -> dict:
    age = (today - published).days
    ttl_days = int(cfg.get("ttl_days", 90))
    retention = int(cfg.get("pinned_retention_days", cfg.get("retention_days", 180)) if pinned
                    else cfg.get("retention_days", 180))
    retained = age <= retention
    searchable = age <= ttl_days
    if age < 0:
        # 미래 날짜(오기입) — 놓치지 않도록 경고 대상, 노출은 허용하되 오늘 기준으로 계산
        searchable = True
    return {
        "ageDays": age,
        "retained": retained,
        "searchable": bool(searchable) if retained else False,
        "ttlExpired": retained and not searchable,
        "ttlExpiresAt": (published + dt.timedelta(days=ttl_days)).isoformat(),
        "retentionExpiresAt": (published + dt.timedelta(days=retention)).isoformat(),
    }


# ──────────────────────────────────────────────
# 4) 안전 검증
# ──────────────────────────────────────────────
def content_hash(items: list[dict], overrides_hash_value: str = "") -> str:
    """학생 화면에 보이는 내용 전체의 지문.
    강조·수정(edited·orig·title/category)·override 와 overridesHash(메모·규칙 포함)까지 넣어,
    관리자 설정만 바뀌어도 워크플로가 커밋을 건너뛰지 않게 한다."""
    keys = ("id", "title", "category", "department", "publishedAt", "url", "hasAttachment", "pinned",
            "searchable", "highlight", "edited", "origTitle", "origCategory", "override")
    canon = [{k: it.get(k) for k in keys} for it in sorted(items, key=lambda x: x["id"])]
    blob = json.dumps({"items": canon, "overridesHash": overrides_hash_value or ""},
                      ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()


def load_existing(path: str) -> dict | None:
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("items"), list):
            return d
    except Exception:  # noqa: BLE001 - 깨진 기존 파일은 없는 것으로 보고(덮어쓰지 않고 새로 검증 후 교체)
        return None
    return None


def validate_safety(rows_parsed: int, rows_invalid_date: int, row_errors: int,
                    auto_included: int, final_included: int, missing_categories: list[str],
                    existing: dict | None, cfg: dict) -> list[str]:
    """실패면 SafetyError, 통과하면 경고 목록.

    건수·급감 검사는 **수동 설정을 반영하기 전(자동 판정)** 기준으로 한다.
    관리자가 공지를 여러 건 수동 제외해도 동기화가 실패(exit 4)하지 않고, 줄었다는 사실만 경고로 남긴다."""
    s = cfg.get("safety", {})
    warnings: list[str] = []

    if rows_parsed < int(s.get("min_parsed_rows", 8)):
        raise SafetyError(f"파싱한 행이 너무 적습니다: {rows_parsed} < 최소 {s.get('min_parsed_rows', 8)} (구조 변경 의심)")
    if rows_parsed:
        ratio = rows_invalid_date / rows_parsed
        max_ratio = float(s.get("max_invalid_date_ratio", 0.05))
        if ratio > max_ratio:
            raise SafetyError(f"등록일 파싱 실패 비율이 높습니다: {rows_invalid_date}/{rows_parsed} ({ratio:.1%}) > {max_ratio:.0%}")
        err_ratio = row_errors / rows_parsed
        max_err = float(s.get("max_row_parse_error_ratio", 0.1))
        if row_errors and err_ratio > max_err:
            raise SafetyError(f"행 파싱 오류가 많습니다: {row_errors}/{rows_parsed} ({err_ratio:.1%}) > {max_err:.0%}")
    if auto_included < int(s.get("min_included_items", 3)):
        raise SafetyError(f"자동 필터 통과 항목이 너무 적습니다: {auto_included} < 최소 {s.get('min_included_items', 3)}")

    if missing_categories:
        msg = "허용 분류인데 이번 수집에 0건인 분류: " + ", ".join(missing_categories)
        if s.get("zero_category_policy", "warn") == "fail":
            raise SafetyError(msg)
        warnings.append(msg)

    # 건수 급감 검사 (직전 정상본의 자동 판정 건수 대비)
    if existing:
        prev_stats = existing.get("scanStats") or {}
        prev_base = prev_stats.get("autoIncluded")
        if prev_base is None:
            prev_base = prev_stats.get("included")
        if prev_base is None:
            prev_base = sum(1 for it in existing.get("items", []) if it.get("searchable", True))
        prev_base = int(prev_base or 0)
        min_prev = int(s.get("drop_check_min_previous", 5))
        drop_ratio = float(s.get("max_drop_ratio", 0.5))
        if prev_base >= min_prev and auto_included < prev_base * (1 - drop_ratio):
            raise SafetyError(
                f"자동 포함 건수가 급감했습니다: 직전 {prev_base}건 → 이번 {auto_included}건 "
                f"(허용 하락률 {drop_ratio:.0%}). 필터 설정·게시판 구조를 확인하세요."
            )
        # 수동 설정으로 최종 노출이 크게 줄었을 때는 동기화를 막지 않고 경고만 남긴다.
        if final_included != auto_included and prev_base >= min_prev and final_included < prev_base * (1 - drop_ratio):
            warnings.append(
                f"관리자 수동 설정으로 포함 건수가 {final_included}건입니다(자동 판정 {auto_included}건, 직전 {prev_base}건). "
                "많이 줄였거나 늘렸다면 관리자 화면의 공지 관리를 확인하세요."
            )
    return warnings


# ──────────────────────────────────────────────
# 5) 문서 조립
# ──────────────────────────────────────────────
def build_document(cfg: dict, rows: list[dict], row_errors: list[str], total_count: int | None,
                   pages_fetched: list[int], existing: dict | None, now: dt.datetime,
                   ov: dict | None = None) -> tuple[dict, dict]:
    """필터·오버라이드·TTL·이전 수집분 이월을 적용해 (new_doc, audit) 을 만든다.

    `cfg` 는 오버라이드가 합쳐진 '최종' 설정이다. 자동 판정(관리자 손대기 전)은
    force_*_ids / highlight_ids 만 비운 cfg_auto 로 같은 규칙을 다시 계산해 구한다.
    """
    today = now.date()
    compiled = {
        "title_block": compile_patterns(cfg.get("layer3_title_block_patterns") or [], "layer3_title_block_patterns"),
        "title_allow": compile_patterns(cfg.get("layer3_title_allow_patterns") or [], "layer3_title_allow_patterns"),
    }
    cfg_auto = dict(cfg)
    cfg_auto["force_include_ids"] = []
    cfg_auto["force_exclude_ids"] = []
    cfg_auto["highlight_ids"] = []

    ov = ov or {}
    patches: dict = ov.get("patches") or {}
    highlight_ids = set(ov.get("highlight_ids") or [])
    ov_hash = overrides_hash(ov) if ov else ""
    ov_updated = str(ov.get("updatedAt") or "") if ov else ""

    allow_cats = list(cfg.get("layer1_category_allowlist") or [])
    retention_default = int(cfg.get("retention_days", 180))

    audit_rows: list[dict] = []
    candidate_rows: list[dict] = []
    included_items: list[dict] = []
    scanned_included = 0
    auto_included = 0
    override_included = 0
    override_excluded = 0
    rows_invalid_date = 0
    categories_seen: set[str] = set()

    prev_by_id: dict[str, dict] = {}
    if existing:
        for it in existing.get("items", []):
            if isinstance(it, dict) and it.get("id"):
                prev_by_id[it["id"]] = it
        for it in prev_by_id.values():
            c = collapse_ws(it.get("category", ""))
            if c:
                categories_seen.add(c)

    for row in rows:
        if row.get("category"):
            categories_seen.add(collapse_ws(row["category"]))
        dec = evaluate_row(row, cfg, compiled)
        dec_auto = evaluate_row(row, cfg_auto, compiled)
        rid = row["id"]
        patch = patches.get(rid)
        is_hl = rid in highlight_ids
        pub: dt.date | None = row.get("publishedDate")
        entry = {
            "row": row,
            "decision": dec,
            "decisionAuto": dec_auto,
            "ttl": None,
            "included": False,
            "autoIncluded": False,
            "exclusionReasons": list(dec["reasons"] if dec.get("override") not in ("include", "highlight") else dec_auto["reasons"]),
            "autoReasons": list(dec_auto["reasons"]),
            "override": dec.get("override"),
            "highlight": is_hl,
            "note": "",
        }
        if pub is None:
            rows_invalid_date += 1
            entry["exclusionReasons"].append("PARSE_INVALID_DATE(" + (row.get("dateRaw") or "빈값") + ")")
            audit_rows.append(entry)
        else:
            if dec_auto["included"]:
                auto_included += 1
            if dec["included"]:
                scanned_included += 1
                if dec.get("override") == "include":
                    override_included += 1
                elif dec.get("override") == "highlight" and not dec_auto["included"]:
                    override_included += 1
                ttl = compute_ttl(pub, bool(row.get("pinned")), today, cfg)
                entry["ttl"] = ttl
                if not ttl["retained"]:
                    entry["included"] = False
                    entry["exclusionReasons"].append(
                        "TTL_RETENTION_EXPIRED(게시일 " + pub.isoformat() + ", " + str(ttl["ageDays"]) + "일 경과 > 보관 "
                        + str(int(cfg.get("pinned_retention_days", retention_default) if row.get("pinned") else retention_default)) + "일)"
                    )
                else:
                    entry["included"] = True
                    prev = prev_by_id.get(rid, {})
                    item = {
                        "id": rid,
                        "source": "home",
                        "title": row["title"],
                        "category": row["category"],
                        "department": row["department"],
                        "publishedAt": pub.isoformat(),
                        "url": row["url"],
                        "hasAttachment": bool(row["hasAttachment"]),
                        "pinned": bool(row["pinned"]),
                        "searchable": bool(ttl["searchable"]),
                        "ttlExpiresAt": ttl["ttlExpiresAt"],
                        "retentionExpiresAt": ttl["retentionExpiresAt"],
                        "firstSeenAt": prev.get("firstSeenAt") or now.isoformat(timespec="seconds"),
                        "lastSeenAt": now.isoformat(timespec="seconds"),
                        "seenInLastScan": True,
                    }
                    apply_item_overrides(item, row["title"], row["category"], patch, is_hl)
                    if dec.get("override") == "include":
                        item["override"] = "include"
                    elif dec.get("override") == "highlight":
                        item["override"] = "highlight"
                    if ttl["ttlExpired"]:
                        entry["note"] = (
                            "노출 TTL 만료(" + str(ttl["ageDays"]) + "일 > " + str(int(cfg.get("ttl_days", 90))) +
                            "일) — 파일에는 보관, searchable=false"
                        )
                    included_items.append(item)
            elif dec.get("override") == "exclude":
                override_excluded += 1
            audit_rows.append(entry)

        # 후보 파일용 행 (이번 스캔 44행 전부)
        c_title, c_cat, c_orig_title, c_orig_cat = row["title"], row["category"], row["title"], row["category"]
        if patch:
            if patch.get("title"):
                c_title = patch["title"]
            if patch.get("category"):
                c_cat = patch["category"]
        candidate_rows.append({
            "id": rid,
            "title": c_title,
            "origTitle": c_orig_title,
            "category": c_cat,
            "origCategory": c_orig_cat,
            "edited": bool(c_title != c_orig_title or c_cat != c_orig_cat),
            "note": (patch or {}).get("note", ""),
            "department": row["department"],
            "publishedAt": pub.isoformat() if pub else None,
            "dateRaw": row.get("dateRaw") or "",
            "url": row["url"],
            "hasAttachment": bool(row["hasAttachment"]),
            "pinned": bool(row["pinned"]),
            "autoIncluded": bool(dec_auto["included"]),
            "included": bool(entry["included"]),
            "reasons": list(entry["exclusionReasons"]),
            "autoReasons": list(dec_auto["reasons"]),
            "override": dec.get("override"),
            "highlight": bool(is_hl),
            "ttl": entry["ttl"],
            "searchable": bool(entry["ttl"]["searchable"]) if entry["ttl"] else False,
            "carried": False,
        })

    # ── 이전 수집분 이월: 이번 스캔 페이지에서 밀려났지만 보관 기간 안이고 아직 이월 가능한 항목 ──
    force_exc = set(cfg.get("force_exclude_ids") or [])
    scanned_ids = {r["id"] for r in rows}          # 이번에 스캔된 글은 제외됐어도 이월하지 않는다
    seen_ids = {it["id"] for it in included_items}
    carried: list[dict] = []
    carried_audit: list[dict] = []
    carried_candidates: list[dict] = []
    if cfg.get("carry_over_previous_items", True) and existing:
        for it in prev_by_id.values():
            if it.get("id") in seen_ids:
                continue
            if it.get("id") in scanned_ids:
                continue
            iid = it.get("id") or ""
            bare = iid[5:] if iid.startswith("home-") else iid
            orig_title = it.get("origTitle") or it.get("title") or ""
            orig_category = it.get("origCategory") or it.get("category") or ""
            patch = patches.get(iid)
            is_hl = iid in highlight_ids
            pub = parse_published(it.get("publishedAt") or "")
            ttl = compute_ttl(pub, bool(it.get("pinned")), today, cfg) if pub else None
            c_title, c_cat = orig_title, orig_category
            if patch:
                if patch.get("title"):
                    c_title = patch["title"]
                if patch.get("category"):
                    c_cat = patch["category"]
            base_cand = {
                "id": iid, "title": c_title, "origTitle": orig_title, "category": c_cat, "origCategory": orig_category,
                "edited": bool(c_title != orig_title or c_cat != orig_category),
                "note": (patch or {}).get("note", ""),
                "department": it.get("department", ""), "publishedAt": it.get("publishedAt") or "",
                "dateRaw": "", "url": it.get("url", ""), "hasAttachment": bool(it.get("hasAttachment")),
                "pinned": bool(it.get("pinned")), "autoIncluded": True, "included": False,
                "reasons": [], "autoReasons": [], "override": None, "highlight": bool(is_hl),
                "ttl": ttl, "searchable": False, "carried": True,
            }
            if iid in force_exc or bare in force_exc or it.get("dataIdx") in force_exc:
                carried_audit.append({"item": it, "reason": "OVERRIDE_FORCE_EXCLUDE"})
                base_cand["reasons"] = ["OVERRIDE_FORCE_EXCLUDE"]
                base_cand["override"] = "exclude"
                carried_candidates.append(base_cand)
                continue
            if pub is None:
                continue
            if not ttl["retained"]:
                carried_audit.append({"item": it, "reason": "TTL_RETENTION_EXPIRED(" + str(ttl["ageDays"]) + "일 경과)"})
                base_cand["reasons"] = ["TTL_RETENTION_EXPIRED(" + str(ttl["ageDays"]) + "일 경과)"]
                base_cand["searchable"] = False
                carried_candidates.append(base_cand)
                continue
            item = dict(it)
            item.pop("origTitle", None)
            item.pop("origCategory", None)
            item.pop("edited", None)
            item.pop("highlight", None)
            item.pop("override", None)
            item.pop("publishedDate", None)
            item["title"] = orig_title
            item["category"] = orig_category
            item["searchable"] = bool(ttl["searchable"])
            item["ttlExpiresAt"] = ttl["ttlExpiresAt"]
            item["retentionExpiresAt"] = ttl["retentionExpiresAt"]
            item["seenInLastScan"] = False
            item["lastSeenAt"] = it.get("lastSeenAt") or now.isoformat(timespec="seconds")
            apply_item_overrides(item, orig_title, orig_category, patch, is_hl)
            if is_hl:
                item["override"] = "highlight"
            carried.append(item)
            base_cand["included"] = True
            base_cand["searchable"] = bool(ttl["searchable"])
            base_cand["highlight"] = bool(is_hl)
            base_cand["override"] = "highlight" if is_hl else None
            carried_candidates.append(base_cand)

    all_items = included_items + carried
    all_items.sort(key=lambda x: (x.get("pinned", False), x.get("publishedAt", ""), x.get("id", "")), reverse=True)

    missing_cats = [c for c in allow_cats if c not in categories_seen]
    warnings = validate_safety(
        rows_parsed=len(rows),
        rows_invalid_date=rows_invalid_date,
        row_errors=len(row_errors),
        auto_included=auto_included,
        final_included=scanned_included,
        missing_categories=missing_cats,
        existing=existing,
        cfg=cfg,
    )

    stats = {
        "rowsParsed": len(rows),
        "rowParseErrors": len(row_errors),
        "invalidDates": rows_invalid_date,
        "autoIncluded": auto_included,                # 자동 판정(관리자 손대기 전) 통과 수 — 안전 검증 기준
        "overrideIncluded": override_included,        # 수동 포함·강조로 살아난 수
        "overrideExcluded": override_excluded,        # 수동 제외 수
        "included": scanned_included,                 # 최종 통과 수(이번 스캔 기준, TTL 전)
        "excluded": len(rows) - scanned_included,
        "newItems": len(included_items),
        "carriedOver": len(carried),
        "searchable": sum(1 for it in all_items if it.get("searchable")),
        "expired": sum(1 for it in all_items if not it.get("searchable")),
        "pinnedIncluded": sum(1 for it in all_items if it.get("pinned")),
        "highlighted": sum(1 for it in all_items if it.get("highlight")),
        "edited": sum(1 for it in all_items if it.get("edited")),
    }

    doc = {
        "schemaVersion": SCHEMA_VERSION,
        "generatedAt": now.isoformat(timespec="seconds"),
        "filterVersion": cfg.get("configVersion"),
        "overridesUpdatedAt": ov_updated,
        "overridesHash": ov_hash,
        "source": {
            "id": "home",
            "name": "유한대학교 홈페이지 공지사항",
            "listUrl": cfg["source"]["listUrl"],
            "pagesFetched": pages_fetched,
            "totalBoardCount": total_count,
        },
        "policy": {
            "ttlDays": int(cfg.get("ttl_days", 90)),
            "retentionDays": int(cfg.get("retention_days", 180)),
            "pinnedRetentionDays": int(cfg.get("pinned_retention_days", cfg.get("retention_days", 180))),
            "freshnessWarnHours": int(cfg.get("freshness_warn_hours", 48)),
            "freshnessStaleHours": int(cfg.get("freshness_stale_hours", 72)),
        },
        "scanStats": stats,
        "validationWarnings": warnings,
        "contentHash": content_hash(all_items, ov_hash),
        "items": all_items,
    }
    candidates = {
        "schemaVersion": SCHEMA_VERSION,
        "generatedAt": now.isoformat(timespec="seconds"),
        "filterVersion": cfg.get("configVersion"),
        "overridesUpdatedAt": ov_updated,
        "overridesHash": ov_hash,
        "stats": stats,
        "rows": candidate_rows,
        "carried": carried_candidates,
        "warnings": warnings,
    }
    audit = {
        "rows": audit_rows,
        "rowErrors": list(row_errors),
        "carried": carried_audit,
        "stats": stats,
        "warnings": warnings,
        "doc": doc,
        "existing": existing,
        "candidates": candidates,
    }
    return doc, audit


# ──────────────────────────────────────────────
# 6) 감사 보고서 (Markdown)
# ──────────────────────────────────────────────
_REASON_KO = {
    "L1_CATEGORY_NOT_ALLOWED": "L1 분류가 허용목록 밖",
    "L2_DEPT_BLOCKED": "L2 차단 부서",
    "L2_DEPT_REVIEW_PENDING": "L2 허용목록에 없는 부서(검토 대기)",
    "L3_TITLE_BLOCKED": "L3 제목 제외어",
    "PARSE_INVALID_DATE": "등록일 파싱 실패",
    "TTL_RETENTION_EXPIRED": "보관 기간(180일) 초과",
    "OVERRIDE_FORCE_EXCLUDE": "수동 제외(force_exclude_ids)",
    "OVERRIDE_HIGHLIGHT": "강조·핀(관리자 지정)",
}


def _md_escape(s: str) -> str:
    return str(s if s is not None else "").replace("|", "\\|").replace("\n", " ")


def _ko_reason(code: str) -> str:
    base = code.split("(", 1)[0]
    return _REASON_KO.get(base, base)


def render_report_md(audit: dict, cfg: dict, report_date: str) -> str:
    doc = audit["doc"]
    st = audit["stats"]
    ex = audit["existing"]
    lines: list[str] = []
    lines.append(f"# 📋 학교 공식 공지 필터 감사 보고서 — {report_date}")
    lines.append("")
    lines.append(f"- 생성 시각: `{doc['generatedAt']}` (KST)")
    lines.append(f"- 원본: {doc['source']['listUrl']} (스캔 페이지 {doc['source']['pagesFetched']}, 게시판 총 {doc['source']['totalBoardCount']}건)")
    lines.append(f"- 필터 설정: `notice_filter.json` ({doc['filterVersion']}) · TTL {doc['policy']['ttlDays']}일 / 보관 {doc['policy']['retentionDays']}일")
    lines.append(f"- 결과: **파싱 {st['rowsParsed']}행 → 포함 {st['included']}건** (이번 스캔 신규 {st['newItems']} + 이월 {st['carriedOver']}) · 검색 노출 {st['searchable']}건 / TTL 만료 보관 {st['expired']}건 · **제외 {st['excluded']}건**")
    if ex and ex.get("scanStats"):
        p = ex["scanStats"]
        lines.append(f"- 직전 정상본: `{ex.get('generatedAt')}` — 파싱 {p.get('rowsParsed')} / 포함 {p.get('included')} / 노출 {p.get('searchable')}")
    if audit["warnings"]:
        lines.append("- ⚠️ 경고: " + " / ".join(audit["warnings"]))
    else:
        lines.append("- 검증: 통과 (구조·날짜·건수 급감 이상 없음)")
    lines.append("")

    # 규칙별 카운트
    counts: dict[str, int] = {}
    for e in audit["rows"]:
        for c in e["exclusionReasons"]:
            counts[c.split("(", 1)[0]] = counts.get(c.split("(", 1)[0], 0) + 1
    lines.append("## 규칙별로 걸린 행 수 (제외된 행 기준 · 한 행에 여러 규칙이 걸릴 수 있음)")
    lines.append("")
    lines.append("| 규칙 | 의미 | 건수 |")
    lines.append("|---|---|---:|")
    for k in ["L1_CATEGORY_NOT_ALLOWED", "L2_DEPT_BLOCKED", "L2_DEPT_REVIEW_PENDING", "L3_TITLE_BLOCKED", "PARSE_INVALID_DATE", "TTL_RETENTION_EXPIRED", "OVERRIDE_FORCE_EXCLUDE"]:
        lines.append(f"| `{k}` | {_REASON_KO[k]} | {counts.get(k, 0)} |")
    lines.append("")

    inc = [e for e in audit["rows"] if e["included"]]
    lines.append(f"## ✅ INCLUDED — {len(inc)}건")
    lines.append("")
    lines.append("| # | 고정 | 분류 | 제목 | 부서 | 게시일 | 첨부 | 노출 | 원문 |")
    lines.append("|---:|:---:|---|---|---|---|:---:|---|---|")
    for i, e in enumerate(inc, 1):
        r = e["row"]
        ttl = e["ttl"]
        status = "노출" if ttl["searchable"] else f"TTL 만료({ttl['ageDays']}일)"
        if e["decision"].get("override") == "include":
            status += " · 수동 포함"
        if e["decision"].get("warnings"):
            status += " · " + ",".join(e["decision"]["warnings"])
        title = _md_escape(r["title"]).replace("[", "\\[").replace("]", "\\]")
        lines.append(
            f"| {i} | {'📌' if r['pinned'] else ''} | {_md_escape(r['category'])} | {title} | "
            f"{_md_escape(r['department'])} | {r['publishedAt']} ({r['dateRaw']}) | {'첨부' if r['hasAttachment'] else ''} | {status} | [원문]({r['url']}) |"
        )
    lines.append("")

    exc = [e for e in audit["rows"] if not e["included"]]
    lines.append(f"## ❌ EXCLUDED — {len(exc)}건")
    lines.append("")
    lines.append("| # | 분류 | 제목 | 부서 | 게시일 | 제외 사유(적용 규칙 전부) | 해석 |")
    lines.append("|---:|---|---|---|---|---|---|")
    for i, e in enumerate(exc, 1):
        r = e["row"]
        if e["ttl"] and e["ttl"]["retained"] is False and e["decision"]["included"]:
            reason = e["exclusionReasons"][0]
        else:
            reason = " · ".join(e["exclusionReasons"]) or "(사유 없음)"
        # 사람이 읽기 쉬운 해석: 번호가 붙은 규칙을 순서대로
        human = "; ".join(
            f"{i2}) {_ko_reason(c)}" for i2, c in enumerate(e["exclusionReasons"], 1)
        )
        title = _md_escape(r["title"]).replace("[", "\\[").replace("]", "\\]")
        lines.append(
            f"| {i} | {_md_escape(r['category'])} | {title} | {_md_escape(r['department'])} | "
            f"{r['publishedAt'] or r['dateRaw']} | `{_md_escape(reason)}` | {_md_escape(human)} |"
        )
    lines.append("")

    if audit["rowErrors"]:
        lines.append("## ⚠️ 행 파싱 오류")
        lines.append("")
        for m in audit["rowErrors"]:
            lines.append(f"- {m}")
        lines.append("")

    if audit["carried"]:
        lines.append("## ↩️ 이월 제외(이전 수집분 중 이번에 빠진 것)")
        lines.append("")
        for c in audit["carried"]:
            it = c["item"]
            lines.append(f"- {it.get('id')} · {_md_escape(it.get('title'))} — `{c['reason']}`")
        lines.append("")

    lines.append("---")
    lines.append("검증 규칙: 분류 허용목록(수업/수강 포함) → 부서 차단/허용 → 제목 제외어. `force_include_ids` 로 언제든 되살릴 수 있습니다. 이 보고서의 판정은 제목·메타데이터만으로 한 것이며 공지 본문·첨부(HWP)는 읽지 않았습니다.")
    lines.append("")
    return "\n".join(lines)


# ──────────────────────────────────────────────
# 7) 실행
# ──────────────────────────────────────────────
def load_config(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
    except FileNotFoundError as e:
        raise ConfigError(f"설정 파일이 없습니다: {path}") from e
    except json.JSONDecodeError as e:
        raise ConfigError(f"설정 JSON 오류({path}): {e}") from e
    for key in ("source", "layer1_category_allowlist"):
        if key not in cfg:
            raise ConfigError(f"설정에 필수 키가 없습니다: {key}")
    src = cfg["source"]
    for key in ("listUrl", "viewUrlTemplate", "userAgent"):
        if not src.get(key):
            raise ConfigError(f"source.{key} 가 비어 있습니다")
    if _FORBIDDEN_UA.search(src["userAgent"]):
        raise ConfigError("source.userAgent 에 서비스·제품 브랜드명(도우미 이름 등)은 넣지 않는다.")
    return cfg


def get_pages(cfg: dict, args) -> tuple[list[tuple[int, str]], list[int]]:
    max_pages = int(getattr(args, "max_pages", None) or cfg["source"].get("maxPages", 2))
    html_dir = getattr(args, "html_dir", None)
    pages: list[tuple[int, str]] = []
    fetched: list[int] = []
    if html_dir:
        for p in range(1, max_pages + 1):
            fp = os.path.join(html_dir, f"page-{p}.html")
            if os.path.exists(fp):
                with open(fp, encoding="utf-8", errors="replace") as f:
                    pages.append((p, f.read()))
                fetched.append(p)
        if not pages:
            raise ConfigError(f"--html-dir 에 page-1.html 이 없습니다: {html_dir}")
        return pages, fetched

    delay = args.delay if getattr(args, "delay", None) is not None else float(cfg["source"].get("delaySeconds", 2.0))
    timeout = int(cfg["source"].get("timeoutSeconds", 25))
    ua = cfg["source"]["userAgent"]
    for p in range(1, max_pages + 1):
        if p > 1:
            time.sleep(max(0.0, delay))
        html_text = http_get(page_url(cfg, p), ua, timeout)
        pages.append((p, html_text))
        fetched.append(p)
        # 첫 페이지가 정상이면 계속, 빈 페이지면 중단(마지막 페이지)
    return pages, fetched


def run(args) -> int:
    base_cfg = load_config(args.config)
    now = now_kst(args.now)
    today_str = now.date().isoformat()
    existing = load_existing(args.output)

    # 관리자 오버라이드(수동 포함·제외·강조·수정·규칙) — 주소가 없거나 실패해도 기준 설정으로 계속
    ov, ov_warnings, ov_source = load_overrides(args, base_cfg)
    cfg = merge_config(base_cfg, ov) if ov else base_cfg
    for w in ov_warnings:
        print(f"[official-notices] OVERRIDES WARN: {w}", file=sys.stderr)

    pages, fetched = get_pages(base_cfg, args)

    all_rows: list[dict] = []
    row_errors: list[str] = []
    seen: set[str] = set()
    total_count = None
    for pno, html_text in pages:
        try:
            parsed = parse_list_html(html_text, base_cfg)
        except StructureError as e:
            if pno == 1:
                raise
            # 2페이지 이후 구조 이상은 경고로 남기고 중단(1페이지는 정상 확보)
            row_errors.append(f"page {pno}: {e}")
            break
        if parsed["totalCount"] is not None:
            total_count = parsed["totalCount"]
        row_errors.extend(f"page {pno}: {m}" for m in parsed["errors"])
        for r in parsed["rows"]:
            if r["dataIdx"] in seen:
                continue
            seen.add(r["dataIdx"])
            all_rows.append(r)

    doc, audit = build_document(cfg, all_rows, row_errors, total_count, fetched, existing, now, ov)
    if ov_warnings:
        # 오버라이드 경고는 동기화를 막지 않고 결과 파일의 validationWarnings 에도 남긴다
        for w in ov_warnings:
            if w not in doc["validationWarnings"]:
                doc["validationWarnings"].append(w)
        audit["candidates"]["warnings"] = list(doc["validationWarnings"])
        doc["contentHash"] = content_hash(doc["items"], doc.get("overridesHash") or "")

    unchanged = bool(existing and existing.get("contentHash") and existing.get("contentHash") == doc["contentHash"])
    if args.skip_if_unchanged and unchanged and os.path.exists(args.output):
        print(
            f"[official-notices] 변경 없음 — 기존 파일 유지: {args.output} "
            f"(hash={doc['contentHash'][:19]}…, 포함 {doc['scanStats']['included']} / 노출 {doc['scanStats']['searchable']})"
        )
        return EXIT_OK

    os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
    tmp = args.output + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, args.output)

    if args.candidates_output:
        cand_path = args.candidates_output
        os.makedirs(os.path.dirname(os.path.abspath(cand_path)), exist_ok=True)
        ctmp = cand_path + ".tmp"
        with open(ctmp, "w", encoding="utf-8") as f:
            json.dump(audit["candidates"], f, ensure_ascii=False, indent=1)
            f.write("\n")
        os.replace(ctmp, cand_path)

    if args.report:
        with open(args.report, "w", encoding="utf-8") as f:
            f.write(render_report_md(audit, cfg, today_str))

    st = doc["scanStats"]
    print(
        f"[official-notices] OK — 파싱 {st['rowsParsed']}행 / 자동 포함 {st.get('autoIncluded', st['included'])}"
        f" → 최종 포함 {st['included']} (수동포함 +{st.get('overrideIncluded', 0)} · 수동제외 -{st.get('overrideExcluded', 0)} · 강조 {st.get('highlighted', 0)} · 수정 {st.get('edited', 0)}) / "
        f"노출 {st['searchable']} / TTL만료보관 {st['expired']} / 제외 {st['excluded']} → {args.output}"
        + (f" (+후보 {args.candidates_output})" if args.candidates_output else "")
        + (f" (+보고서 {args.report})" if args.report else "")
        + (f" [overrides: {ov_source}]" if ov_source else "")
    )
    for w in doc["validationWarnings"]:
        print(f"[official-notices] WARN: {w}", file=sys.stderr)
    return EXIT_OK


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="유한대 홈페이지 공지 수집기 (notices-mvp)")
    ap.add_argument("--config", default=os.path.join(SCRIPT_DIR, "notice_filter.json"), help="필터 설정 JSON")
    ap.add_argument("--output", default=os.path.normpath(os.path.join(SCRIPT_DIR, "..", "official-notices.json")),
                    help="출력 JSON (기본: 저장소 루트 official-notices.json — index.html 과 같은 배포 경로)")
    ap.add_argument("--report", default=None, help="감사 보고서(Markdown) 경로 (선택)")
    ap.add_argument("--overrides-url", default=None,
                    help="관리자 오버라이드 JSON 주소(없으면 환경변수 NOTICE_OVERRIDES_URL). 없거나 실패해도 기준 설정으로 계속")
    ap.add_argument("--overrides-file", default=None, help="테스트용: 오버라이드 JSON 파일 경로(주소 대신)")
    ap.add_argument("--candidates-output", default=None,
                    help="이번 스캔 전체 행의 판정을 담은 notice-candidates.json 경로 (선택)")
    ap.add_argument("--skip-if-unchanged", action="store_true", help="contentHash 가 같으면 파일을 다시 쓰지 않음")
    ap.add_argument("--html-dir", default=None, help="네트워크 대신 page-1.html, page-2.html ... 로컬 파일 사용")
    ap.add_argument("--max-pages", type=int, default=None, help="최대 스캔 페이지(기본: 설정값)")
    ap.add_argument("--delay", type=float, default=None, help="페이지 요청 사이 대기 초(기본: 설정값)")
    ap.add_argument("--now", default=None, help="기준 시각 ISO8601 (테스트용, 예: 2027-01-01T08:40:00+09:00)")
    return ap


def main(argv=None) -> int:
    args = build_arg_parser().parse_args(argv)
    try:
        return run(args)
    except NoticeError as e:
        print(f"[official-notices] ERROR ({type(e).__name__}, exit {e.exit_code}): {e}", file=sys.stderr)
        print("[official-notices] 기존 official-notices.json 은 변경하지 않았습니다(last-good 유지).", file=sys.stderr)
        return e.exit_code
    except Exception as e:  # noqa: BLE001
        print(f"[official-notices] ERROR (예상치 못한 오류): {type(e).__name__}: {e}", file=sys.stderr)
        print("[official-notices] 기존 official-notices.json 은 변경하지 않았습니다(last-good 유지).", file=sys.stderr)
        return EXIT_SAFETY


if __name__ == "__main__":
    sys.exit(main())
