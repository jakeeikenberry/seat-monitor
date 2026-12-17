#!/usr/bin/env python3
"""Purdue seat monitor.

Polls Purdue's public Schedule of Classes (Banner 9, no login) for the sections
in config.json and sends a push notification through ntfy when a watched section
goes from full to having open seats.

Usage:
  python monitor.py                # normal run (what GitHub Actions does)
  python monitor.py --dry-run      # print what it sees; no alerts, no state saved
  python monitor.py --test-notify  # send one test push to your phone
"""
import argparse
import json
import os
import random
import re
import string
import sys
import time
from pathlib import Path

import requests

BASE = "https://apps.mypurdue.purdue.edu/StudentRegistrationSsb/ssb"
SEARCH_PAGE = BASE + "/term/termSelection?mode=search"
HEADERS = {
    "User-Agent": "personal-seat-monitor (one student, 5 minute interval)",
    "Accept": "application/json, text/javascript, */*; q=0.01",
}
STATE_FILE = Path("state/state.json")
FAIL_ALERT_AFTER = 6  # consecutive failed runs (~30 min) before a "monitor is broken" push


class BannerError(Exception):
    pass


def norm(section):
    """'023' and '23' should match."""
    return str(section).strip().lstrip("0").upper() or "0"


def req(session, method, url, tries=3, **kw):
    last = None
    for i in range(tries):
        try:
            r = session.request(method, url, timeout=20, **kw)
            r.raise_for_status()
            return r
        except requests.RequestException as e:
            last = e
            time.sleep(2 * (i + 1))
    raise last


def as_json(r, what):
    try:
        return r.json()
    except ValueError:
        raise BannerError(f"{what}: response was not JSON (status {r.status_code}): "
                          f"{r.text[:200]!r}")


def new_session():
    s = requests.Session()
    s.headers.update(HEADERS)
    r = req(s, "GET", SEARCH_PAGE)
    m = re.search(r'synchronizerToken"\s+content="([^"]+)"', r.text)
    s.sync_token = m.group(1) if m else None
    return s


def resolve_term(s, cfg):
    if cfg.get("term_code"):
        return str(cfg["term_code"])
    wanted = cfg["term_name"].lower()
    r = req(s, "GET", BASE + "/classSearch/getTerms",
            params={"searchTerm": "", "offset": 1, "max": 50})
    terms = as_json(r, "getTerms")
    for t in terms:
        if wanted in t.get("description", "").lower():
            return t["code"]
    avail = ", ".join(f"{t.get('description')} ({t.get('code')})" for t in terms)
    raise BannerError(f"term '{cfg['term_name']}' not found. Available: {avail}")


def bind_term(s, term):
    """Tell the server which term this session is searching. Returns the session id."""
    uid = "".join(random.choices(string.ascii_lowercase + string.digits, k=5)) + str(int(time.time() * 1000))
    headers = {"X-Synchronizer-Token": s.sync_token} if getattr(s, "sync_token", None) else {}
    req(s, "POST", BASE + "/term/search", params={"mode": "search"}, headers=headers,
        data={"term": term, "studyPath": "", "studyPathText": "",
              "startDatePicker": "", "endDatePicker": "", "uniqueSessionId": uid})
    return uid


def search_course(s, term, uid, subj, num):
    params = {
        "txt_subject": subj, "txt_courseNumber": num, "txt_term": term,
        "startDatePicker": "", "endDatePicker": "", "uniqueSessionId": uid,
        "pageOffset": 0, "pageMaxSize": 500,
        "sortColumn": "subjectDescription", "sortDirection": "asc",
    }
    r = req(s, "GET", BASE + "/searchResults/searchResults", params=params)
    j = as_json(r, f"search {subj} {num}")
    if not j.get("success"):
        raise BannerError(f"search {subj} {num}: server said success=false")
    data = j.get("data") or []
    try:  # clear the server-side search form so the next search starts clean
        req(s, "POST", BASE + "/classSearch/resetDataForm", tries=1)
    except requests.RequestException:
        pass
    return data


def rows_from_data(data, course_name, wanted):
    """wanted: {section: label}. Returns (rows, missing_sections)."""
    by_sec = {norm(d.get("sequenceNumber", "")): d for d in data}
    rows, missing = [], []
    for sec, label in wanted.items():
        d = by_sec.get(norm(sec))
        if not d:
            missing.append(f"{course_name} section {sec}")
            continue
        if d.get("seatsAvailable") is None:
            raise BannerError(f"{course_name} {sec}: no seatsAvailable field in response")
        rows.append({
            "key": f"{course_name} {norm(sec)}",
            "course": course_name,
            "section": sec,
            "label": d.get("scheduleTypeDescription") or label,
            "crn": d.get("courseReferenceNumber", "?"),
            "capacity": d.get("maximumEnrollment"),
            "remaining": int(d["seatsAvailable"]),
            "wl_remaining": d.get("waitAvailable"),
        })
    return rows, missing


def check_all(cfg):
    rows, problems, missing = [], [], []
    try:
        s = new_session()
        term = resolve_term(s, cfg)
        uid = bind_term(s, term)
    except (requests.RequestException, BannerError) as e:
        return rows, [f"setup failed: {e}"], missing, None
    for course in cfg["courses"]:
        subj, num = course["subject"].upper(), str(course["number"])
        name = f"{subj} {num}"
        try:
            data = search_course(s, term, uid, subj, num)
            if not data:
                problems.append(f"{name}: search returned no sections (term {term})")
                continue
            r, m = rows_from_data(data, name, course["sections"])
            rows += r
            missing += m
        except (requests.RequestException, BannerError) as e:
            problems.append(f"{name}: {e}")
        time.sleep(1)  # be polite
    return rows, problems, missing, term


def notify(title, body, priority="high", tags="bell", click=None):
    topic = os.environ.get("NTFY_TOPIC")
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh")
    if not topic:
        print(f"[no NTFY_TOPIC set] would send: {title} | {body}")
        return False
    headers = {"Title": title, "Priority": priority, "Tags": tags}
    if click:
        headers["Click"] = click
    r = requests.post(f"{server}/{topic}", data=body.encode("utf-8"), headers=headers, timeout=15)
    r.raise_for_status()
    return True


def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2))


def print_table(rows, problems, missing, term):
    if term:
        print(f"term code: {term}")
    for r in rows:
        wl = "n/a" if r["wl_remaining"] is None else r["wl_remaining"]
        print(f"{r['course']:<12} {r['label']:<11} sec {r['section']:<4} CRN {r['crn']}  "
              f"seats open {r['remaining']}/{r['capacity']}  waitlist open: {wl}")
    for m in missing:
        print(f"NOT FOUND: {m}")
    for p in problems:
        print(f"PROBLEM: {p}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--test-notify", action="store_true")
    ap.add_argument("--config", default="config.json")
    args = ap.parse_args()

    if args.test_notify:
        ok = notify("Seat monitor test", "If you can read this, push alerts work.", tags="white_check_mark")
        print("sent" if ok else "not sent (set NTFY_TOPIC)")
        return 0

    cfg = json.loads(Path(args.config).read_text())
    rows, problems, missing, term = check_all(cfg)
    print_table(rows, problems, missing, term)
    if args.dry_run:
        return 1 if problems else 0

    state = load_state()
    prev_open = state.get("open", {})
    new_open = dict(prev_open)

    for r in rows:
        is_open = r["remaining"] > 0
        new_open[r["key"]] = is_open
        if is_open and not prev_open.get(r["key"]):
            wl = "" if r["wl_remaining"] is None else f" Waitlist spots: {r['wl_remaining']}."
            try:
                notify(f"SEAT OPEN: {r['course']} {r['label']} {r['section']}",
                       f"{r['remaining']} of {r['capacity']} seats open (CRN {r['crn']}).{wl} Register now.",
                       priority="urgent", tags="rotating_light", click=SEARCH_PAGE)
            except requests.RequestException as e:
                print(f"notify failed: {e}")
                new_open[r["key"]] = False  # retry next run

    # monitor-health alerts
    if problems:
        state["fails"] = state.get("fails", 0) + 1
        if state["fails"] >= FAIL_ALERT_AFTER and not state.get("fail_alerted"):
            try:
                notify("Seat monitor is failing", "; ".join(problems)[:500], tags="warning")
                state["fail_alerted"] = True
            except requests.RequestException as e:
                print(f"notify failed: {e}")
    else:
        state["fails"] = 0
        state["fail_alerted"] = False

    if missing and state.get("missing_alerted") != sorted(missing):
        try:
            notify("Section(s) not found", ", ".join(missing)[:500] +
                   ". Check the section numbers and term in config.json.", tags="warning")
            state["missing_alerted"] = sorted(missing)
        except requests.RequestException as e:
            print(f"notify failed: {e}")
    elif not missing:
        state.pop("missing_alerted", None)

    state["open"] = new_open
    save_state(state)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
