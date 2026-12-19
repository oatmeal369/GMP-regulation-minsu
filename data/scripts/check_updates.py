#!/usr/bin/env python3
"""
GMP 규제·가이드라인 통합 포털 - 자동 링크/개정 점검 스크립트

기능:
1. data/guidelines.json 내 모든 공식 URL의 HTTP 상태, ETag, Last-Modified, Content-Length 점검
   - 공공기관(law.go.kr, mfds.go.kr 등)의 봇 차단/일시 오류 시 기존 검증 항목을 삭제하거나 손상시키지 않고
     link_status를 "check_needed"로만 안전하게 표시합니다.
2. ICH 공식 Quality Guidelines 페이지에서 신규 database.ich.org PDF 링크 후보를 스캔합니다.
3. 점검 결과를 data/guidelines.json (meta.last_checked, 각 항목 link_status 등) 및
   data/update_report.txt에 기록합니다.
"""

from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, unquote

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent.parent
DATA_PATH = ROOT / "data" / "guidelines.json"
REPORT_PATH = ROOT / "data" / "update_report.txt"

ICH_INDEX_PAGES = [
    ("Q", ["https://www.ich.org/page/quality-guidelines", "https://www.ich.org/page/quality%E2%80%93guidelines"]),
    ("S", ["https://www.ich.org/page/safety-guidelines", "https://www.ich.org/page/safety%E2%80%93guidelines"]),
    ("E", ["https://www.ich.org/page/efficacy-guidelines", "https://www.ich.org/page/efficacy%E2%80%93guidelines"]),
    ("M", ["https://www.ich.org/page/multidisciplinary-guidelines", "https://www.ich.org/page/multidisciplinary%E2%80%93guidelines"]),
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (compatible; GMP-Portal-LinkChecker/1.0; "
        "+https://github.com/)"
    ),
    "Accept": "text/html,application/pdf,application/xhtml+xml,*/*;q=0.8",
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
}

TIMEOUT = 15
RETRIES = 2
SLEEP_BETWEEN_REQ = 0.25


def today_kst() -> str:
    kst = timezone(timedelta(hours=9))
    return datetime.now(kst).strftime("%Y-%m-%d")


def fetch_headers(session: requests.Session, url: str) -> tuple[int | None, dict[str, str], str | None]:
    """HEAD 우선 시도 후 403/405/실패 시 GET(stream=True)로 폴백."""
    last_err: str | None = None
    for attempt in range(RETRIES):
        try:
            resp = session.head(url, headers=HEADERS, timeout=TIMEOUT, allow_redirects=True)
            if resp.status_code in (403, 405, 400) or resp.status_code >= 500:
                resp = session.get(url, headers=HEADERS, timeout=TIMEOUT, allow_redirects=True, stream=True)
                status = resp.status_code
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                resp.close()
                return status, hdrs, None
            return resp.status_code, {k.lower(): v for k, v in resp.headers.items()}, None
        except requests.RequestException as exc:
            last_err = str(exc)
            time.sleep(0.5 * (attempt + 1))
    return None, {}, last_err


def normalize_url(url: str) -> str:
    return unquote(url.strip()).rstrip("/")


def scan_ich_candidates(session: requests.Session, existing_urls: set[str]) -> list[dict[str, str]]:
    """ICH 공식 Q/S/E/M Guidelines 페이지에서 미등록 database.ich.org PDF 링크 탐색."""
    normalized_existing = {normalize_url(u) for u in existing_urls}
    found: dict[str, dict[str, str]] = {}

    for branch, urls in ICH_INDEX_PAGES:
        for page_url in urls:
            try:
                resp = session.get(page_url, headers=HEADERS, timeout=TIMEOUT, allow_redirects=True)
                if resp.status_code != 200:
                    continue
                soup = BeautifulSoup(resp.text, "html.parser")
                for a in soup.find_all("a", href=True):
                    href = urljoin(page_url, a["href"].strip())
                    if "database.ich.org" not in href or ".pdf" not in href.lower():
                        continue
                    norm = normalize_url(href)
                    if norm in normalized_existing or norm in found:
                        continue
                    text = " ".join(a.get_text(" ", strip=True).split()) or Path(norm).name
                    if re.search(r"presentation|training|workplan|concept.?paper", href, re.I):
                        continue
                    found[norm] = {"branch": branch, "title": f"[ICH-{branch}] {text[:150]}", "url": href, "source": page_url}
                break
            except requests.RequestException:
                continue

    return list(found.values())[:40]


def check_all(data: dict[str, Any]) -> tuple[dict[str, Any], str]:
    items = data.get("items", [])
    checked_date = today_kst()
    session = requests.Session()

    ok_count = 0
    changed_list: list[str] = []
    check_needed_list: list[str] = []
    existing_urls: set[str] = set()

    for item in items:
        url = item.get("url", "").strip()
        if not url:
            continue
        existing_urls.add(url)

        code = item.get("code", item.get("id", ""))
        title = item.get("title_ko", "")

        status_code, hdrs, err = fetch_headers(session, url)
        item["last_checked"] = checked_date

        prev_etag = item.get("etag")
        prev_lm = item.get("last_modified")
        prev_cl = item.get("content_length")

        new_etag = hdrs.get("etag")
        new_lm = hdrs.get("last-modified")
        new_cl = hdrs.get("content-length")

        if status_code is not None and 200 <= status_code < 400:
            changed_reasons = []
            if prev_etag and new_etag and prev_etag != new_etag:
                changed_reasons.append(f"ETag 변경 ({prev_etag} -> {new_etag})")
            if prev_lm and new_lm and prev_lm != new_lm:
                changed_reasons.append(f"Last-Modified 변경 ({prev_lm} -> {new_lm})")
            if prev_cl and new_cl and prev_cl != new_cl:
                changed_reasons.append(f"Content-Length 변경 ({prev_cl} -> {new_cl})")

            if new_etag:
                item["etag"] = new_etag
            if new_lm:
                item["last_modified"] = new_lm
            if new_cl:
                item["content_length"] = new_cl

            if changed_reasons:
                item["link_status"] = "changed"
                changed_list.append(f"- [{code}] {title} | {', '.join(changed_reasons)} | {url}")
            else:
                item["link_status"] = "ok"
                ok_count += 1
        else:
            # 봇 차단/일시 오류여도 기존 URL/메타데이터는 절대 삭제하지 않음
            item["link_status"] = "check_needed"
            reason = f"HTTP {status_code}" if status_code is not None else f"연결 오류 ({err})"
            check_needed_list.append(f"- [{code}] {title} | {reason} | {url}")

        time.sleep(SLEEP_BETWEEN_REQ)

    new_ich = scan_ich_candidates(session, existing_urls)

    data["meta"] = {
        "portal_name": data.get("meta", {}).get("portal_name", "GMP 규제·가이드라인 통합 포털"),
        "last_checked": checked_date,
        "total_items": len(items),
        "ok_count": ok_count,
        "changed_count": len(changed_list),
        "check_needed_count": len(check_needed_list),
        "new_ich_candidates": new_ich,
    }

    lines = [
        "GMP 규제·가이드라인 통합 포털 - 자동 링크/개정 점검 리포트",
        f"최종 점검일: {checked_date} (KST)",
        f"총 검증 항목: {len(items)}건 "
        f"(정상: {ok_count}건 / 변경 감지: {len(changed_list)}건 / 확인 필요: {len(check_needed_list)}건)",
        "",
    ]

    lines.append(f"[1] 변경 감지 링크 ({len(changed_list)}건)")
    if changed_list:
        lines.extend(changed_list)
    else:
        lines.append("- 없음")
    lines.append("")

    lines.append(f"[2] 수동 확인 필요 링크 ({len(check_needed_list)}건)")
    if check_needed_list:
        lines.extend(check_needed_list)
    else:
        lines.append("- 없음")
    lines.append("")

    lines.append(f"[3] 신규 ICH PDF 후보 ({len(new_ich)}건)")
    if new_ich:
        for cand in new_ich:
            lines.append(f"- {cand['title']} | {cand['url']}")
    else:
        lines.append("- 없음")

    return data, "\n".join(lines) + "\n"


def main() -> int:
    if not DATA_PATH.exists():
        print(f"ERROR: {DATA_PATH} not found", file=sys.stderr)
        return 1

    with DATA_PATH.open("r", encoding="utf-8") as f:
        data = json.load(f)

    updated_data, report = check_all(data)

    with DATA_PATH.open("w", encoding="utf-8") as f:
        json.dump(updated_data, f, ensure_ascii=False, indent=2)
        f.write("\n")

    with REPORT_PATH.open("w", encoding="utf-8") as f:
        f.write(report)

    print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
