#!/usr/bin/env python3
"""The demo plan, and putting it back.

    python3 demo/restore.py --print              the plan file on standard output
    python3 demo/restore.py https://<server>/s/<token> [--via http://127.0.0.1:8080]
                                                 replaces the plan of that edit link with the demo (RestorePlan);
                                                 --via sends it to that address instead (the server itself, inside its
                                                 container: the link's own address may be out of reach from there)

The demo is a plan anyone may change through an edit link (the start page offers it with --demo-url); a timer puts it back
every night (2026-12-03, the user: "We will also make a demo plan which we restore nightly."). The dates start at the
coming Sunday, so the demo never lies in the past. Only the standard library: the server's image runs it with its own
Python (podman exec). The names are invented, the same as scripts/seed-demo.sh; never put real ones here.
"""

import datetime
import hashlib
import json
import sys
import urllib.error
import urllib.parse
import urllib.request

TASKS = ["Singing", "Sound", "Video"]
PEOPLE = {  # name -> the tasks they take
    "Kari Test": {"Sound": "good", "Video": "good"},
    "Ola Sample": {"Sound": "good", "Singing": "good"},
    "Mona Example": {"Sound": "good", "Singing": "good"},
    "Pia Demo": {"Video": "good"},
    "Ingrid Sample": {"Video": "good", "Singing": "good"},
    "Njål Example": {"Singing": "good", "Sound": "poor"},
    "Sunniva Test": {"Singing": "good", "Video": "good"},
    "Jon Demo": {"Sound": "good", "Singing": "good"},
}
WEEKS = 16
THEMES = ["Welcome back", "Harvest", "Open doors", "Family day", "Advent"]


def pick(*key: object) -> int:
    """A number 0-99 that is the same for the same key, every night."""
    return hashlib.sha256(repr(key).encode()).digest()[0] * 100 // 256


def plan_file(today: datetime.date) -> dict:
    task_id = {name: i + 1 for i, name in enumerate(TASKS)}
    person_id = {name: i + 1 for i, name in enumerate(PEOPLE)}
    first = today + datetime.timedelta(days=(6 - today.weekday()) % 7 or 7)  # the coming Sunday
    events = []
    for week in range(WEEKS):
        date = first + datetime.timedelta(weeks=week)
        answers = []
        for name, pid in person_id.items():
            n = pick(name, week)  # the same answers for the same week of the demo
            level = "" if n < 25 else "never" if n < 35 else "poor" if n < 45 else "good"
            note = "Only after 11" if level == "poor" and n % 3 == 0 else ""
            if level or note:
                answers.append({"person": pid, "level": level, "note": note})
        events.append({
            "date": date.isoformat(),
            "start_time": "11:00",
            "end_time": "12:30",
            "details": [{"field": 1, "value": THEMES[week // 4 % len(THEMES)]}] if week % 4 == 0 else [],
            "places": [{"task": t, "slots": 2 if name == "Singing" else 1} for name, t in task_id.items()],
            "cells": [{"task": task_id["Singing"], "label": "Guest choir", "fills": 2}] if week == 5 else [],
            "selections": [],
            "answers": answers,
        })
    return {
        "format": "dutyplan.plan",
        "version": 1,
        "name": "Demo",
        "weights": {},
        "person_sections": [],
        "people": [{"id": pid, "name": name, "section": 0,
                    "tasks": [{"task": task_id[t], "level": lv} for t, lv in PEOPLE[name].items()]}
                   for name, pid in person_id.items()],
        "task_sections": [],
        "tasks": [{"id": i, "name": name, "section": 0} for name, i in task_id.items()],
        # Sound + Video is not set: «bad» (impractical); neither can be combined with Singing
        "combinations": [{"a": task_id["Singing"], "b": task_id["Sound"], "level": "cannot"},
                         {"a": task_id["Singing"], "b": task_id["Video"], "level": "cannot"}],
        "fields": [{"id": 1, "name": "Theme", "frozen": False}],
        "events": events,
    }


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def restore(link: str, plan: dict, via: str = "") -> str:
    """Opens the link (keeping its cookie), then replaces its plan. Returns the plan's address."""
    agent = {"User-Agent": "dutyplan-demo-restore/1"}  # a proxy in front may refuse urllib's own
    if via:
        link = urllib.parse.urljoin(via, urllib.parse.urlparse(link).path)
    opener = urllib.request.build_opener(NoRedirect)
    try:
        opener.open(urllib.request.Request(link, headers=agent))
        raise SystemExit(f"{link} did not redirect: is it a share link?")
    except urllib.error.HTTPError as e:
        if e.code not in (302, 303):
            raise SystemExit(f"{link}: {e.code}")
        where, cookies = e.headers.get("Location", ""), e.headers.get_all("Set-Cookie") or []
    cookie = next((c.split(";")[0] for c in cookies if c.startswith("__Host-dutyplan-links=")), "")
    parts = urllib.parse.urlparse(urllib.parse.urljoin(link, where)).path.split("/")  # /o/<org>/p/<plan>
    if not cookie or len(parts) != 5 or parts[1] != "o" or parts[3] != "p":
        raise SystemExit(f"{link} is not a link to a plan (it went to {where})")
    org, slug = urllib.parse.unquote(parts[2]), urllib.parse.unquote(parts[4])
    body = json.dumps({"org": org, "plan": slug, "file": plan}).encode()
    req = urllib.request.Request(urllib.parse.urljoin(link, "/dutyplan.v1.PlanService/RestorePlan"), data=body,
                                 headers={**agent, "Content-Type": "application/json", "Cookie": cookie})
    try:
        urllib.request.urlopen(req)
    except urllib.error.HTTPError as e:
        raise SystemExit(f"RestorePlan: {e.code} {e.read().decode(errors='replace')[:300]}")
    return f"/o/{org}/p/{slug}"


def main(argv: list[str]) -> None:
    plan = plan_file(datetime.date.today())
    if argv == ["--print"]:
        json.dump(plan, sys.stdout, ensure_ascii=False, indent=1)
        print()
    elif len(argv) in (1, 3) and argv[0].startswith(("http://", "https://")) and (len(argv) == 1 or argv[1] == "--via"):
        print("demo: restored", restore(argv[0], plan, argv[2] if len(argv) == 3 else ""))
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
