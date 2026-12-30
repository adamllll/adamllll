#!/usr/bin/env python3
"""Render The Pelican Delivery Service from GitHub's daily contribution calendar."""

from __future__ import annotations

import argparse
import base64
import html
import json
import math
import os
import re
import sys
import urllib.request
from datetime import date, timedelta
from pathlib import Path
from xml.etree import ElementTree

USERNAME = os.environ.get("PROFILE_LOGIN", "adamllll")
GRAPHQL_URL = "https://api.github.com/graphql"
PUBLIC_CALENDAR_URL = f"https://github.com/users/{USERNAME}/contributions"
QUERY = """
query ProfileActivity($login: String!) {
  user(login: $login) {
    contributionsCollection {
      contributionCalendar {
        weeks { contributionDays { date contributionCount } }
      }
    }
  }
}
"""


def request(url: str, *, token: str | None = None, payload: dict | None = None) -> str:
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"{USERNAME}-profile-activity",
    }
    if payload is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=30) as response:
        return response.read().decode("utf-8")


def graphql_calendar(token):
    raw = request(GRAPHQL_URL, token=token, payload={"query": QUERY, "variables": {"login": USERNAME}})
    body = json.loads(raw)
    if body.get("errors"):
        raise ValueError("GraphQL query failed")
    calendar = body["data"]["user"]["contributionsCollection"]["contributionCalendar"]
    return [
        {"date": day["date"], "count": day["contributionCount"]}
        for week in calendar["weeks"]
        for day in week["contributionDays"]
    ]


def public_calendar():
    raw = request(PUBLIC_CALENDAR_URL)
    days_by_date: dict[str, int] = {}
    cell_pattern = re.compile(
        r"<td\b(?P<attrs>[^>]*)>\s*</td>\s*<tool-tip\b[^>]*>(?P<tip>.*?)</tool-tip>",
        re.I | re.S,
    )
    for match in cell_pattern.finditer(raw):
        attrs = match.group("attrs")
        if "ContributionCalendar-day" not in attrs:
            continue
        date_match = re.search(r'data-date="([^"]+)"', attrs)
        if not date_match:
            continue
        tip = html.unescape(re.sub(r"<[^>]+>", "", match.group("tip")))
        count_match = re.search(r"([\d,]+)\s+contributions?", tip, re.I)
        if not count_match and not re.search(r"No contributions", tip, re.I):
            raise ValueError("Unrecognized calendar tooltip")
        days_by_date[date_match.group(1)] = int(count_match.group(1).replace(",", "")) if count_match else 0

    return [{"date": day, "count": count} for day, count in days_by_date.items()]


def validate(rows):
    days = sorted((date.fromisoformat(row["date"]), row["count"]) for row in rows)
    if not 364 <= len(days) <= 371:
        raise ValueError(f"Incomplete calendar ({len(days)} days)")
    for i, (day, count) in enumerate(days):
        if day != days[0][0] + timedelta(days=i) or type(count) is not int or count < 0:
            raise ValueError(f"Invalid calendar entry for {day}")
    return days[-364:]


def load_days(path):
    if path:
        return validate(json.loads(path.read_text(encoding="utf-8-sig"))["days"])
    token = os.getenv("PROFILE_STATS_TOKEN") or os.getenv("GH_TOKEN")
    if token:
        try:
            return validate(graphql_calendar(token))
        except (OSError, KeyError, TypeError, ValueError) as error:
            print(f"GraphQL unavailable ({type(error).__name__}), using public calendar", file=sys.stderr)
    return validate(public_calendar())


def api_dispatch(token):
    api = "https://api.github.com"
    events = json.loads(request(f"{api}/users/{USERNAME}/events/public?per_page=100", token=token))
    for event in events:
        repo = event["repo"]["name"]
        if event["actor"]["login"] != USERNAME or repo == f"{USERNAME}/{USERNAME}":
            continue
        payload = event["payload"]
        if event["type"] == "PushEvent":
            sha = payload.get("head")
        elif event["type"] == "PullRequestEvent":
            number = payload["number"] if "number" in payload else payload["pull_request"]["number"]
            pr = json.loads(request(f"{api}/repos/{repo}/pulls/{number}", token=token))
            if pr["user"]["login"] != USERNAME:
                continue
            sha = pr["head"]["sha"]
        else:
            continue
        if not sha:
            continue
        commit = json.loads(request(f"{api}/repos/{repo}/commits/{sha}", token=token))
        if (commit.get("author") or {}).get("login") == USERNAME:
            return dict(repo=repo.split("/")[-1], sha=sha, date=event["created_at"])


def atom_dispatch():
    feed = ElementTree.fromstring(request(f"https://github.com/{USERNAME}.atom"))
    for entry in feed.findall("{*}entry"):
        if entry.findtext("{*}author/{*}name") != USERNAME:
            continue
        url = entry.find("{*}link").get("href")
        match = re.fullmatch(r"https://github.com/[\w.-]+/([\w.-]+)/(pull/\d+|compare/.+|commit/\w+)", url)
        if not match or match[1] == USERNAME:
            continue
        if not match[2].startswith("pull/"):
            hashes = re.findall(r"/commit/([a-f0-9]{40})", entry.findtext("{*}content") or "")
            if not hashes:
                continue
            url = url.split("/compare/")[0].split("/commit/")[0] + "/commit/" + hashes[0]
        # Verify the patch author even when Adam pushed someone else's commit.
        try:
            patch = request(url + ".patch")
        except OSError:
            continue
        commits = re.findall(r"^From ([a-f0-9]{40}) .*\nFrom: (.*)", patch, re.M)
        hashes = [sha for sha, author in commits
                  if re.search(rf"[+<]{re.escape(USERNAME)}@users\.noreply\.github\.com>", author, re.I)]
        if hashes:
            return dict(repo=match[1], sha=hashes[-1], date=entry.findtext("{*}published"))


def load_dispatch(path, offline):
    if path:
        dispatch = json.loads(path.read_text(encoding="utf-8-sig"))
    elif offline:
        return None
    else:
        token = os.getenv("PROFILE_STATS_TOKEN") or os.getenv("GH_TOKEN")
        dispatch = None
        try:
            dispatch = api_dispatch(token)
        except (OSError, KeyError, TypeError, ValueError) as error:
            print(f"Events unavailable ({type(error).__name__}), using Atom", file=sys.stderr)
        if not dispatch:
            try:
                dispatch = atom_dispatch()
            except (OSError, ElementTree.ParseError) as error:
                print(f"Dispatch unavailable ({type(error).__name__})", file=sys.stderr)
    if dispatch and (not re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", dispatch["repo"])
                     or not re.fullmatch(r"[a-fA-F0-9]{7,40}", dispatch["sha"])):
        raise ValueError("Invalid dispatch repository or SHA")
    return dispatch


def ledger(days, dispatch, night):
    title, ink, stats = ("#F4ECDD", "#E5D9C4", "#E5BA73") if night else ("#1E242B", "#2D353E", "#5C432A")
    latest = ""
    if dispatch:
        repo = dispatch["repo"]
        if len(repo) > 20:
            repo = repo[:19] + "…"
        latest = f"LATEST DISPATCH · {repo} @ {dispatch['sha'][:7]}"
    delivered = sum(n for _, n in days)
    active = sum(n > 0 for _, n in days)
    accent = "#ffd08b" if night else "#923e24"
    return f"""
    <g font-family="Georgia,'Times New Roman',serif" fill="{ink}" stroke="none">
      <text x="42" y="51" fill="{title}" font-size="37" font-weight="bold" textLength="594" lengthAdjust="spacingAndGlyphs">THE PELICAN DELIVERY SERVICE</text>
      <text x="42" y="82" font-size="24"><tspan font-weight="bold">{html.escape(USERNAME)}</tspan> · Software delivery, the hard way.</text>
      <path d="M42 94H636M1030 94H1554" stroke="{stats}" stroke-width="1.5"/>
      <text x="42" y="118" font-family="Arial,sans-serif" font-size="16" letter-spacing=".8">Java &amp; Go · Distributed Systems · AI Infra · Tooling</text>
      <g text-anchor="end" font-weight="bold">
        <text x="1554" y="51" fill="{title}" font-size="34">{delivered:,} DELIVERED<tspan fill="{stats}" font-size="18"> · {active} ACTIVE DAYS</tspan></text>
        <text x="1554" y="82" font-family="monospace" font-size="16" letter-spacing="1">STAFF 1 · BICYCLES 1 · 52-WEEK LOG</text>
        <text x="1554" y="118" font-family="monospace" font-size="17" fill="{accent}">{latest}</text>
      </g>
    </g>"""


def rack(days, night):
    if night:
        wood, edge, shade = "#693219", "#e79b49", "#34170b"
        colors = ("#16100C", "#C8AD7A", "#66C292", "#FFC44D", "#FF6E4E")
    else:
        wood, edge, shade = "#855031", "#dda36d", "#452617"
        colors = ("#332116", "#E8CFA0", "#78BC96", "#F5B43B", "#E5583B")
    column_width = 838 / 52
    row_height = 222 / 7
    centers = [424 + (week + .5) * column_width for week in range(52)]
    # Each column covers seven consecutive dates, with Sunday in row zero.
    months = {}
    for week in range(52):
        midpoint = days[week * 7 + 3][0]
        months.setdefault((midpoint.year, midpoint.month), []).append(centers[week])
    labels = []
    for (_, month), columns in months.items():
        name = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()[month-1]
        center = max(444, min(1242, sum(columns) / len(columns)))
        labels.append(f'<text x="{center:.1f}" y="195">{name}</text>')
    parcels = []
    for i, (day, count) in enumerate(days):
        if count:
            row = (day.weekday() + 1) % 7
            x = centers[i // 7]
            y = 202 + (row + .5) * row_height
            tier = 1 + (count >= 3) + (count >= 7) + (count >= 15)
            parcels.append(f'<use href="#p{tier}" x="{x:.2f}" y="{y:.2f}"><title>{day} · {count}</title></use>')
    dividers = "".join(f"M{424 + i * column_width:.2f} 202v222" for i in range(1, 52))
    dividers += "".join(f"M424 {202 + i * row_height:.2f}h838" for i in range(1, 7))
    swatches = "".join(
        f'<rect x="{1102 + i * 20}" y="428" width="16" height="13" rx="1" fill="{color}"/>'
        for i, color in enumerate(colors)
    )
    return f"""
    <defs>
      <rect id="box" x="-7" y="-13.75" width="14" height="27.5" rx="1.3"/>
      <g id="p1"><use href="#box" fill="{colors[1]}"/><path d="M0 -13v8M-6 -6H6" stroke="#a07142"/></g>
      <g id="p2"><use href="#box" fill="{colors[2]}"/><path d="M-6 -8H6M-6 9H6" stroke="#356950"/></g>
      <g id="p3"><use href="#box" fill="{colors[3]}"/><path d="M-3 -13V13M-6 -4H6" stroke="#fff0b7"/></g>
      <g id="p4"><use href="#box" fill="{colors[4]}"/><path d="M-3 -13V13M-6 3H6" stroke="#ffce91"/><path d="M0 -11h5v8H0Z" fill="#fff5da" stroke="none"/></g>
      <linearGradient id="walnut">
        <stop stop-color="{wood}"/><stop offset=".46" stop-color="{edge}"/><stop offset="1" stop-color="{wood}"/>
      </linearGradient>
      <linearGradient id="glint"><stop stop-color="#ffe2a0" stop-opacity="0"/><stop offset=".5" stop-color="#ffe2a0" stop-opacity=".21"/><stop offset="1" stop-color="#ffe2a0" stop-opacity="0"/></linearGradient>
      <clipPath id="shelves"><rect x="424" y="202" width="838" height="222"/></clipPath>
      <g id="corbel" fill="url(#walnut)">
        <path d="M-16 0H15L9 9V23H-6Q-5 8 -16 5Z"/>
        <path d="M-12 5H12M5 6V22M-6 21H8"/>
        <path d="M-8 7Q-2 10 -2 19" stroke="{edge}"/>
      </g>
    </defs>
    <g stroke="{shade}">
      <use href="#corbel" transform="translate(442 436)"/>
      <use href="#corbel" transform="translate(1252 436) scale(-1 1)"/>
      <rect x="414" y="169" width="858" height="260" fill="url(#walnut)"/>
      <path d="M417 174V424M1265 174V424" stroke="{edge}"/>
      <path d="M421 174V424M1269 174V424"/>
      <path d="M422 155H1273L1270 168V176H416V168Z" fill="url(#walnut)"/>
      <rect x="426" y="148" width="850" height="8" rx="2" fill="url(#walnut)"/>
      <path d="M428 150H1274M418 164H1271M417 169H1270" stroke="{edge}"/>
      <path d="M420 158H1272M417 166H1270" stroke-width="2.5"/>
      <rect x="424" y="176" width="838" height="26" fill="{wood}"/>
      <rect x="424" y="202" width="838" height="222" fill="{colors[0]}"/>
      <path d="{dividers}" stroke="{wood}" stroke-width="1.1"/>
      <rect x="410" y="424" width="866" height="12" rx="2" fill="url(#walnut)"/>
      <path d="M412 426H1274" stroke="{edge}"/>
      <path d="M413 433H1273"/>
    </g>
    <g fill="#ffebbc" stroke="none" text-anchor="middle" font-family="Georgia,serif" font-weight="bold" font-size="18">{''.join(labels)}</g>
    <g stroke="#28170e" stroke-width=".9">{''.join(parcels)}</g>
    <g clip-path="url(#shelves)"><rect class="sweep" x="314" y="202" width="110" height="222" stroke="none" fill="url(#glint)"/></g>
    <g stroke="#402112" stroke-width=".9">
      <rect x="1042" y="425" width="215" height="19" rx="3" fill="#dcac61"/>
      <path d="M1045 426.5H1254" stroke="#ffe2a0"/>
      {swatches}
      <g font-family="Georgia,serif" font-weight="bold" font-size="13" fill="#34170b" stroke="none">
        <text x="1055" y="439">LESS</text><text x="1204" y="439">MORE</text>
      </g>
      <path d="M1047 434h2M1250 434h2" stroke-width="2"/>
    </g>"""


def ground():
    return """
    <defs>
      <radialGradient id="contact"><stop stop-color="#261408" stop-opacity=".52"/><stop offset="1" stop-color="#261408" stop-opacity="0"/></radialGradient>
      <clipPath id="glass"><rect x="1469" y="257" width="73" height="111" rx="32"/></clipPath>
    </defs>
    <g clip-path="url(#glass)" stroke="none" fill="#ffdc79" opacity=".65">
      <path class="beam" style="transform-origin:1506px 290px" d="M1454 280L1506 290 1454 300ZM1558 280L1506 290 1558 300Z"/>
    </g>"""


def power():
    return """
    <defs>
      <radialGradient id="pool"><stop stop-color="#ffc460" stop-opacity=".3"/><stop offset="1" stop-color="#ffae32" stop-opacity="0"/></radialGradient>
      <radialGradient id="shade"><stop stop-color="#111820"/><stop offset=".72" stop-color="#101720" stop-opacity=".84"/><stop offset="1" stop-color="#101720" stop-opacity="0"/></radialGradient>
    </defs>
    <g class="light" fill="url(#pool)" stroke="none">
      <ellipse cx="800" cy="122" rx="119" ry="56"/>
      <ellipse cx="800" cy="311" rx="380" ry="255"/>
      <ellipse cx="800" cy="588" rx="383" ry="68"/>
    </g>
    <g class="outage" stroke="none" fill="url(#shade)">
      <ellipse cx="800" cy="325" rx="482" ry="415"/>
      <ellipse cx="800" cy="586" rx="452" ry="78"/>
      <ellipse cx="800" cy="118" rx="77" ry="12" fill="#40301f"/>
    </g>
    <g class="motor">
      <svg x="307" y="469" width="93" height="70" viewBox="307 469 93 70">
        <use href="#stage"/>
      </svg>
      <circle cx="355" cy="434" r="13" fill="#f3cf92" stroke="none"/>
      <path d="M362 423l4 5" stroke="#bf4222" stroke-width="3"/>
      <path class="needle" style="transform-origin:355px 434px" d="M355 437V422" stroke-width="2.5"/>
      <circle cx="355" cy="434" r="2" fill="#442511"/>
      <path d="M354 493h9l-8 12h9l-15 17 5-13h-9Z" fill="#f5ba49" stroke="#5d2f16"/>
      <path class="surge" d="M325 414l-9-10 8 1-4-10M350 401l7-10-6 1 6-14M377 410l11-12-8 2 7-13" stroke="#ffe284" stroke-width="3"/>
    </g>
    <g class="surge">
      <path class="current" d="M292 477V449Q292 395 339 396Q397 398 397 349V199Q397 134 461 134H586C720 134 704 9 790 36L799 48V62" stroke="#fff9b0" stroke-width="3" stroke-dasharray="14 27"/>
    </g>"""


DAY = """
    @keyframes patrol{0%,90%,100%{transform:translateX(-224px)}40%,50%{transform:translateX(224px)}}
    @keyframes turn{0%,99%,100%{transform:scaleX(1)}49%{transform:scaleX(-1)}}
    @keyframes brake{0%,80%,96%,100%{transform:rotate(0)}84%{transform:rotate(2.6deg)}90%{transform:rotate(-1deg)}}
    @keyframes lurch{0%,99%,100%{transform:rotate(0)}8%,79%{transform:rotate(-2deg)}84%{transform:rotate(7deg)}91%{transform:rotate(-3deg)}}
    @keyframes hop{0%,80%,94%,100%{transform:translateY(0)}85%{transform:translateY(-15px) rotate(6deg)}90%{transform:translateY(2px)}}
    @keyframes coast{0%,81%,100%{opacity:0}10%,74%{opacity:1}}
    @keyframes puff{from{transform:translate(0,0) scale(.3);opacity:1}to{transform:translate(-39px,-17px) scale(1.3);opacity:0}}
    .patrol{animation:patrol 10s cubic-bezier(.27,.05,.65,.94) infinite}
    .turn,.label{animation:turn 10s steps(1,end) infinite}
    .brake{animation:brake 5s ease-in-out infinite}
    .tower{animation:lurch 5s ease-in-out infinite}
    .hop{animation:hop 5s ease-in-out infinite}
    .trail{animation:coast 5s linear infinite}
    .dust{animation:puff .85s ease-out infinite}
"""

NIGHT = """
    @keyframes dip{0%,44%,65%,100%{opacity:1}45%{opacity:.22}47%{opacity:.72}49%,52%{opacity:.16}54%,58%{opacity:.55}56%{opacity:.19}}
    @keyframes panic{0%,45%,90%,100%{opacity:0}46%,86%{opacity:1}}
    @keyframes stare{0%,45%,90%,100%{opacity:1}46%,86%{opacity:0}}
    @keyframes sprint{0%,57%,94%,100%{transform:rotate(0)}61%,86%{transform:rotate(10deg)}}
    @keyframes rattle{
      0%,58%,87%,100%{transform:rotate(0)}
      60%,64%,68%,72%,76%,80%,84%{transform:rotate(-2.5deg)}
      62%,66%,70%,74%,78%,82%,86%{transform:rotate(2.5deg)}
    }
    .tower{animation:rattle 8s ease-in-out infinite}
    @keyframes burst{0%,57%,88%,100%{opacity:0}59%,86%{opacity:1}}
    @keyframes spray{0%{transform:translate(0,0);opacity:0}8%,75%{opacity:1}100%{transform:translate(-41px,-18px);opacity:0}}
    @keyframes shake{0%,58%,87%,100%{transform:translateX(0)}
      60%,64%,68%,72%,76%,80%,84%{transform:translateX(-1.8px)}
      62%,66%,70%,74%,78%,82%,86%{transform:translateX(1.8px)}}
    @keyframes darken{0%,44%,64%,100%{opacity:0}45%,49%,52%,56%{opacity:.93}47%,54%,58%{opacity:.48}}
    .outage{animation:darken 8s linear infinite}
    .light{animation:dip 8s linear infinite}
    @keyframes gauge{0%,44%,94%,100%{transform:rotate(15deg)}49%,53%,58%{transform:rotate(-82deg)}51%,56%{transform:rotate(-72deg)}62%,86%{transform:rotate(63deg)}}
    @keyframes flow{to{stroke-dashoffset:-82}}
    @keyframes drive{0%{stroke-dashoffset:0}58%{stroke-dashoffset:-280}86%{stroke-dashoffset:-840}100%{stroke-dashoffset:-980}}
    .needle{animation:gauge 8s ease-in-out infinite}
    .current{animation:flow .28s linear infinite}
    .belt{animation:drive 8s linear infinite}
    .alarm{animation:panic 8s linear infinite}
    .brow{animation:stare 8s linear infinite}
    .sprint{animation:sprint 8s ease-in-out infinite}
    .surge{animation:burst 8s linear infinite}
    .drop{animation:spray .5s ease-out infinite}
    .motor{animation:shake 8s linear infinite}
"""


def motion(night):
    # Each interval is one full revolution. Duplicate the final pose during stops.
    turns = (0, 29, 58, 65, 72, 79, 86, 100) if night else (0, 27, 54, 80)
    speed = 8 if night else 5
    frames = {}
    joints = {"near": [], "far": []}
    for k in range(24):
        theta = math.tau * k / 24
        stroke = math.sin(2 * theta)
        bounce = -5 * stroke
        pose = {
            "torso": f"translateY({bounce:.3f}px) rotate({2.2*stroke:.3f}deg)",
            "head": f"rotate({-3*stroke:.3f}deg)",
            "wing": f"rotate({3.5*stroke:.3f}deg)",
            "load": f"translateY({-abs(bounce)*.44:.3f}px) rotate({1.8*stroke:.3f}deg)",
        }
        for side, hip, angle in (("near", 696, theta), ("far", 706, theta + math.pi)):
            dx = 714 + 26 * math.cos(angle) - hip
            dy = 598 + 26 * math.sin(angle) - 519 - bounce
            distance = math.hypot(dx, dy)
            assert distance + 8 < 2 * BONE
            # Forward circle intersection, with the shin angle relative to the thigh.
            bend = math.degrees(math.acos(distance / (2 * BONE)))
            thigh = math.degrees(math.atan2(dy, dx)) - bend
            joints[side].append((bounce, thigh, 2 * bend))
        for name, transform in pose.items():
            frames.setdefault(name, []).append(transform)
    # Split the linear interpolation error between each key and its midpoint.
    for side, samples in joints.items():
        for k, sample in enumerate(samples):
            previous, following = samples[k - 1], samples[(k + 1) % len(samples)]
            lift, thigh, knee = (v + (2*v - a - b) / 16
                                 for a, v, b in zip(previous, sample, following))
            frames.setdefault(side+"Hip", []).append(f"translateY({lift:.4f}px) rotate({thigh:.5f}deg)")
            frames.setdefault(side+"Knee", []).append(f"rotate({knee:.5f}deg)")
            frames.setdefault(side+"Foot", []).append(f"rotate({-thigh-knee:.5f}deg)")
    static = "".join(f".{name}{{transform:{poses[0]}}}" for name, poses in frames.items())
    moving = []
    for name, poses in frames.items():
        steps = []
        for k, transform in enumerate(poses):
            times = [f"{start+(end-start)*k/24:.4f}".rstrip("0").rstrip(".") + "%"
                     for start, end in zip(turns, turns[1:])]
            if k == 0:
                times.extend(["100%"] if night else ["80%", "100%"])
            steps.append(f"{','.join(times)}{{transform:{transform}}}")
        moving.append(f"@keyframes {name}{{{''.join(steps)}}}.{name}{{animation:{name} {speed}s linear infinite}}")
    rotation = "".join(f"{t}%{{transform:rotate({i*360}deg)}}" for i, t in enumerate(turns))
    if not night:
        rotation += "100%{transform:rotate(1080deg)}"
    story = NIGHT if night else DAY
    return f"""<style>
    {static}
    .lid{{transform:scaleY(0)}} .outage,.drop,.alarm,.dust,.dash,.surge{{opacity:0}}
    @media (prefers-reduced-motion:no-preference){{
      {''.join(moving)}
      {story}
      @keyframes crank{{{rotation}}}

      @keyframes inspect{{55%,100%{{transform:translateX(918px)}}}}
      @keyframes blink{{0%,93%,100%{{transform:scaleY(0)}}95%,98%{{transform:scaleY(1)}}}}
      @keyframes scan{{from{{transform:rotate(-22deg)}}to{{transform:rotate(22deg)}}}}

      @keyframes dash{{from{{transform:translateX(18px);opacity:0}}50%{{opacity:.8}}to{{transform:translateX(-23px);opacity:0}}}}
      .spin{{animation:crank {speed}s linear infinite}}
      .sweep{{animation:inspect 12s ease-in-out infinite}}
      .lid{{animation:blink 4s ease-in-out infinite}}
      .beam{{animation:scan 2.5s ease-in-out alternate infinite}}
      .tail,.bag{{animation:wag .5s ease-in-out alternate infinite}}
      @keyframes wag{{from{{transform:rotate(-4deg)}}to{{transform:rotate(4deg)}}}}
      .dash{{animation:dash .85s linear infinite}}
    }}</style>"""


BONE = 66


def leg(side):
    near = side == "near"
    skin = "var(--gold)" if near else "var(--ochre)"
    down = "url(#down)" if near else "#ceb18a"
    return f"""
    <g transform="translate({696 if near else 706} 519)" fill="{skin}">
      <g class="{side}Hip">
        <path d="M22 -7L65 -6C75 -6 75 7 65 7L22 7Z"/>
        <path fill="{down}" d="M-8 -17Q20 -25 36 -11Q46 -3 39 -5Q45 6 36 2Q40 13 30 9Q11 20 -8 16Z"/>
        <path d="M43 -3L64 -3" stroke="#ffd681" stroke-width="1.6"/>
        <g transform="translate({BONE} 0)"><g class="{side}Knee">
          <path d="M0 -6Q24 -7 66 -5V5Q22 8 0 7" />
          <circle r="5.6" stroke="none"/>
          <path d="M5 -3L53 -2" stroke="#ffcd69" stroke-width="1.7"/>
          <path d="M48 -4l1 3m4 -3l1 3" stroke="#a95721" stroke-width="1.2"/>
          <g transform="translate({BONE} 0)"><g class="{side}Foot">
            <rect x="-14" y="-1" width="30" height="7" rx="3" fill="var(--navy)"/>
            <path d="M-6 -9Q0 -13 9 -10L28 -5Q35 -1 26 -1Q33 5 21 3Q19 8 9 3L-6 0Q-12 -2 -6 -9Z" stroke-width="2.3"/>
            <path d="M12 -5L26 -1M9 -3L21 3" stroke="#9e501d" stroke-width="1.3"/>
            <circle cy="2" r="2" fill="#ffdd86" stroke-width="1.2"/>
          </g></g>
        </g></g>
      </g>
    </g>"""


def parcel(x, y, w, h, color, bow=False):
    tie = round(w * .43)
    knot = '<path d="M0 0C-27 -9 -12 -23 0 0C12 -24 27 -9 0 0" fill="none" stroke="var(--edge)" stroke-width="4"/><path d="M0 0C-27 -9 -12 -23 0 0C12 -24 27 -9 0 0" fill="none" stroke="#FFFBF2" stroke-width="1.7"/>' if bow else ""
    return f"""<g transform="translate({x} {y})" stroke-width="2.4">
      <rect width="{w}" height="{h}" rx="4" fill="{color}"/>
      <path d="M3 4H{w-4}M3 4V{h-4}" stroke="#ffe5a0" stroke-width="2"/>
      <path d="M{w-9} 2h7v{h-4}h-7Z" stroke="none" fill="#763617" opacity=".36"/>
      <path d="M{w-10} 2V{h-1}" stroke-width="1.2"/>
      <path d="M2 3l11 10L2 {h-3}M{w-11} 2l-8 9 8 {h-14}" stroke="#8e5125" opacity=".7" stroke-width="1.3"/>
      <path d="M{tie-6} 1h12v10l-3 -2 -3 2 -3 -2 -3 2Z" fill="#ffdf99" stroke="none"/>
      <path d="M{tie} 0V{h}M1 {h//2}H{w-1}" stroke="var(--edge)" stroke-width="4"/>
      <path d="M{tie} 0V{h}M1 {h//2}H{w-1}" stroke="#FFFBF2" stroke-width="1.6"/>
      <path d="M{w-27} 5h13v9h-13ZM{w-25} 12l5 -5m0 5l5 -5" fill="none" stroke="var(--red)" stroke-width="1.3"/>
      <g transform="translate({tie} 0)">{knot}</g></g>"""


def courier(night):
    sweat = """
        <g class="alarm" transform="translate(719 320) rotate(-14) scale(1.5)" fill="var(--gold)">
          <path d="M-5 -14H5L3 5H-3Z" stroke-width="2.5"/><circle cy="12" r="3.5"/>
          <path d="M-12 -3l-7 -5M11 -7l4 -8" stroke="#ffe590"/>
        </g>
        <g class="surge" fill="#70d9ff" stroke-width="1.8">
          <path class="drop" d="M719 386q-28 -2 -19 -14q7 -6 19 14Z"/>
          <path class="drop" style="animation-delay:-.34s" d="M722 395q-30 9 -24 -4q5 -8 24 4Z"/>
        </g>""" if night else ""
    return f"""
    <g transform="translate(0 9)"><g class="sprint" style="transform-origin:696px 505px">
    <g class="torso" style="transform-origin:696px 505px" fill="url(#down)">
      <g class="tail" style="transform-origin:677px 482px"><path d="M692 458L640 473Q644 482 658 482L642 490Q660 504 683 496Z" fill="var(--navy)"/>
      <path d="M674 470l-23 7 11 1 -11 11 25 -4" fill="#f3e7d1" stroke-width="1.6"/></g>
      <path d="M751 431C742 427 727 418 731 408L769 404C762 419 791 426 779 454C772 493 728 535 679 520Q646 509 654 486Q669 424 751 431Z"/>
      <path d="M656 491Q698 534 761 486Q720 539 673 515Q659 507 656 491" fill="#af8566" opacity=".32" stroke="none"/>
      <path d="M746 431q14 1 19 10M671 503q8 6 16 6" fill="none" stroke-width="1.8"/>
      <path d="M734 423l-1 6 6 -4 5 4 2 -7 11 2 -4 -7" stroke="none"/>
      <path d="M727 418q-3 10 5 15l-1 -6 13 10 -2 -8 12 4" stroke-width="2"/>
      <g transform="translate(0 30)"><g class="head" style="transform-origin:749px 407px">
        <path d="M734 411Q717 395 726 373Q750 349 770 375L781 385L759 407" stroke="none"/>
        <path d="M735 411Q713 387 730 369Q757 355 772 379L783 386" fill="none"/>
        <g transform="translate(755 389) rotate(-11) scale(.90 1) translate(-755 -389)">
        <path d="M755 389C766 377 783 383 797 391L850 419Q861 426 855 434Q851 430 847 431Q800 445 765 412Q751 400 755 389Z" fill="var(--gold)"/>
        <path d="M756 393Q759 382 780 390L844 420Q853 424 855 433L849 428Q802 405 777 396Q761 390 756 397" fill="#ffcf70" stroke-width="2"/>
        <path d="M766 404Q798 438 841 430" stroke="#ffdc72" stroke-width="2.5" fill="none"/>
        <path d="M774 387l4 1" stroke-width="2"/>
        <path d="M766 405Q793 438 841 430Q799 444 766 405" fill="var(--ochre)" stroke="none"/>
        <path d="M766 398Q798 406 846 428" stroke="#b65c21" fill="none" stroke-width="1.5"/>
        <path d="M782 389l45 22" stroke="#fff1ba" stroke-width="2.2"/>
        </g>
        <circle cx="758" cy="382" r="9.3" fill="#FFFBF2" stroke-width="2"/>
        <circle cx="761" cy="383" r="4.3" fill="var(--edge)" stroke="none"/>
        <circle cx="762" cy="381" r="1.3" fill="white" stroke="none"/>
        <g class="brow">
          <path d="M747 380v-9h22v11Z" fill="#FFFBF2" stroke="none"/>
          <path d="M747 380l22 2" stroke-width="2.8"/>
        </g>
        <g transform="translate(758 380)"><g class="lid"><path d="M-10 0H10V11H-10Z" stroke="none"/><path d="M-9 5q8 5 18 0" stroke-width="2"/></g></g>
        <path d="M722 376Q704 369 725 360Q761 342 767 351Q772 355 767 366L737 379Z" fill="var(--navy)"/>
        <path d="M718 368Q730 357 762 350" stroke="var(--gold)" stroke-width="2" fill="none"/>
        <path d="M721 375Q738 363 769 362L771 370Q744 370 724 382Z" fill="#17283c"/>
        <path d="M746 371Q776 363 783 374Q768 377 746 371Z" fill="var(--navy)" stroke-width="2.2"/>
        <path d="M740 372L764 364" stroke="var(--gold)" stroke-width="1.6"/>
        <path d="M750 372q16 4 31 1" stroke="var(--gold)" stroke-width="1.6"/>
        <circle cx="764" cy="363" r="4.3" fill="var(--gold)" stroke-width="1.8"/>
        <circle cx="740" cy="372" r="2.5" fill="var(--gold)" stroke-width="1.3"/>{sweat}
      </g></g>
      <path d="M703 481Q746 433 763 449" fill="none" stroke-width="8"/>
      <path d="M703 481Q746 433 763 449" fill="none" stroke="var(--red)" stroke-width="3.6"/>
      <g transform="translate(663 462) rotate(13)"><g class="bag" style="transform-origin:44px 0">
        <rect width="56" height="43" rx="7" fill="#743921"/>
        <path d="M4 3H52V32Q52 39 44 39H5Z" fill="#a55332" stroke-width="1.6"/>
        <path d="M0 3Q1 -2 9 -2H56L52 17Q51 22 46 22H4Q-1 22 0 17Z" fill="#894329"/>
        <path d="M4 2H50M6 18H47" stroke="#e49a5e" stroke-dasharray="2 3" stroke-width="1.2"/>
        <path d="M12 12v18h5V12ZM36 12v18h5V12Z" stroke-width="1.7" fill="#63301e"/>
        <path d="M10 15h9v8h-9ZM34 15h9v8h-9Z" fill="var(--gold)" stroke-width="1.6"/>
        <path d="M14 15v4M38 15v4" stroke-width="1.6"/>
      </g></g>
    </g></g></g>
    <g class="wing" style="transform-origin:817px 491px" fill="url(#down)">
      <path d="M750 455C767 447 769 467 809 478Q824 482 821 494Q820 501 816 497Q811 504 807 499Q800 507 792 500Q782 507 768 500Q757 504 748 496Q739 498 733 491" />
      <path d="M743 470q13 19 24 11l-2 -5q13 15 23 10l-3 -5q14 11 23 6" fill="none" stroke="#916d50" stroke-width="1.7"/>
      <path d="M750 461q13 -4 23 9" stroke="#ffedb9" stroke-width="3" fill="none"/>
      <path d="M748 496l7 -6M768 500l7 -6M792 500l5 -5M807 499l-2 -5M816 497l-2 -6M726 482q8 3 14 -3" stroke-width="1.9" fill="none"/>
    </g>"""


def belt(x, y, radius):
    # The common external tangents share a unit normal at both pulleys.
    dx, dy = x - 429, y - 502
    angle = math.atan2(dy, dx)
    offset = math.acos((34 - radius) / math.hypot(dx, dy))
    contacts = []
    for theta in (angle - offset, angle + offset):
        nx, ny = math.cos(theta), math.sin(theta)
        contacts.append((f"{429 + 34*nx:.3f} {502 + 34*ny:.3f}",
                         f"{x + radius*nx:.3f} {y + radius*ny:.3f}"))
    (a, b), (d, c) = contacts
    return f"M{a}L{b}A{radius:g} {radius:g} 0 0 1 {c}L{d}A34 34 0 1 1 {a}Z"


def machinery(night, dispatch):
    repo = dispatch["repo"] if dispatch else "POST"
    label = repo if len(repo) <= 9 else repo[:8] + "…"
    paper = "#FFEDC8" if night else "#FFFBF2"
    rim = "var(--gold)"
    kraft, buff = "var(--ochre)", "var(--gold)"
    spokes = "".join(f'<path transform="rotate({i*30})" d="M0 0V-48"/>' for i in range(12))
    frame = "M622 594L677 526H844L714 598Z M668 508L714 598M823 489L871 594M821 489H809"
    stays = "M553 521L622 594V521M538 521H674M871 594L861 519H918L871 594"
    weave = "".join(f"M{x} 479l{(885-x)*.2:.1f} 37" for x in range(846, 926, 7))
    trail = "" if night else """
      <g class="trail">
        <path class="dash" d="M513 571h46m-25 9h28m-51 22h46m-30 9h26" stroke-width="2"/>
        <g transform="translate(571 642)" fill="#FFFBF2" stroke-width="1.6">
          <path class="dust" d="M0 0q-12 -17 -16 -6q-10 -2 -9 6Z"/>
          <circle class="dust" style="animation-delay:-.31s" r="5"/>
          <circle class="dust" style="animation-delay:-.59s" r="3"/>
        </g>
      </g>"""
    scale, axle_y = 1.26, 559
    axle_x = 800 + (622 - 746.5) * scale
    pulley = f"""
      <g transform="translate(622 594)" stroke="var(--ink)">
        <g transform="scale({1 / scale}) translate({-axle_x} {-axle_y})" stroke-width="5">
          <defs><path id="belt" d="{belt(axle_x, axle_y, 14 * scale)}"/></defs>
          <use href="#belt" stroke="#291c13"/>
          <use class="belt" href="#belt" stroke="#d59b55" stroke-dasharray="9 5" stroke-width="2"/>
        </g>
        <circle r="14" fill="var(--navy)" stroke-width="2"/>
        <path class="spin" d="M-12 0H12M0 -12V12" stroke="var(--gold)"/>
        <circle r="4" fill="var(--gold)" stroke="var(--edge)"/>
      </g>""" if night else ""
    return f"""
    {motion(night)}
    <defs>
      <linearGradient id="down" x2="0" y2="1"><stop offset=".76" stop-color="{paper}"/><stop offset="1" stop-color="#E6D6B8"/></linearGradient>
      <g id="wheel" transform="scale(.834)" fill="none" stroke="var(--ink)">
        <circle r="53" stroke-width="10"/><circle r="53" stroke="var(--navy)" stroke-width="5"/>
        <circle r="48" stroke="{rim}" stroke-width="2"/>
        <g stroke-width="1.5">{spokes}</g>
        <path d="M-5 -46h10" stroke="{rim}" stroke-width="4"/>
      </g>
    </defs>
    <g class="patrol">
    <g class="turn" style="transform-origin:775px 594px">
    <ellipse cx="800" cy="{axle_y + 61}" rx="270" ry="15" stroke="none" fill="url(#contact)"/>
    <g transform="translate(800 {axle_y}) scale({scale}) translate(-746.5 -594)">
    <g class="brake" style="transform-origin:871px 642px">
    <g stroke="var(--edge)" stroke-linecap="round" stroke-linejoin="round" stroke-width="2.55" fill="none">
      {trail}
      <g transform="translate(622 594)"><use class="spin" href="#wheel"/></g>
      <g transform="translate(871 594)"><use class="spin" href="#wheel"/></g>
      <path d="M572 585A51 51 0 0 1 672 585M823 612A52 52 0 0 1 893 547" stroke-width="7"/>
      <path d="M572 585A51 51 0 0 1 672 585M823 612A52 52 0 0 1 893 547" stroke="var(--navy)" stroke-width="3"/>
      <path d="{stays}" stroke-width="6"/><path d="{stays}" stroke="var(--ochre)" stroke-width="2.6"/>
      <path d="M514 518H670" stroke-width="10"/><path d="M514 518H670" stroke="var(--ochre)" stroke-width="4"/>
      <g transform="translate(0 515) scale(1 .92) translate(0 -515)"><g class="tower" style="transform-origin:608px 515px"><g class="load" style="transform-origin:608px 515px">
        {parcel(521,462,64,52,kraft)}{parcel(585,462,73,52,"var(--sage)")}
        {parcel(546,423,59,39,buff)}{parcel(605,423,55,39,kraft)}
        {parcel(576,388,75,35,"var(--red)",True)}
        <path d="M532 468l42 41m-43 0l44 -41" stroke="#7b4922" stroke-width="1.5"/>
      </g></g></g>
      <g transform="translate(714 598)"><g class="spin farCrank"><path d="M0 0H-26" stroke-width="7"/><path d="M0 0H-26" stroke-width="3" stroke="var(--ochre)"/></g></g>
      {leg("far")}
      <path d="M719 592L765 527H844L828 552H751Z" fill="var(--navy)"/>
      <path d="M764 529H846L829 557H746Z" fill="var(--navy)"/>
      <path d="{frame}" stroke-width="10"/><path d="{frame}" stroke="var(--navy)" stroke-width="4.8"/>
      <path d="{frame}" stroke="{rim}" stroke-width="1" transform="translate(-1 -1)"/>
      <path d="M653 516l11 3 -11 3 11 3 -11 3h29l-10 -3 10 -3 -10 -3 10 -3" stroke-width="2"/>
      <path d="M647 504Q646 497 663 498L696 506Q701 513 687 514H658Q646 513 647 504Z" fill="#743b22"/>
      <path d="M651 504q0 7 11 7h26" stroke="#f4b779" stroke-width="1.5" stroke-dasharray="2 3"/>
      <rect x="772" y="532" width="59" height="21" rx="4" fill="var(--gold)" stroke-width="1.7"/>
      <path d="M776 536h.1M827 549h.1" stroke-width="2.6"/>
      <text class="label" style="transform-origin:801px 542px" x="801" y="547" text-anchor="middle" font-family="Georgia,serif" font-size="14" font-weight="bold" stroke="none" fill="var(--edge)">QIN-29</text>
      <path d="M622 585L714 577A21 21 0 1 1 714 619L622 603A9 9 0 0 1 622 585Z" fill="var(--navy)"/>
      <path d="M625 590L700 582M625 600L700 612" stroke="#8b8b79" stroke-width="1.5"/>
      <g transform="translate(714 598)"><g class="spin nearCrank">
        <circle r="17" stroke="var(--gold)" stroke-dasharray="3 2.34"/>
        <path d="M-13 0H13M0 -13V13" stroke="#93978c" stroke-width="4"/>
        <path d="M0 0H26" stroke-width="8"/><path d="M0 0H26" stroke="var(--gold)" stroke-width="3.5"/>
        <circle r="6" fill="var(--gold)"/>
      </g></g>
      <g fill="var(--gold)"><circle cx="871" cy="594" r="7"/><circle cx="622" cy="594" r="8"/><circle cx="871" cy="594" r="2"/></g>
      <path d="M819 489Q842 484 832 499L840 514" stroke-width="9"/>
      <path d="M819 489Q842 484 832 499L840 514" stroke="var(--gold)" stroke-width="4"/>
      <g class="hop" style="transform-origin:885px 480px">{parcel(851,450,69,34,"var(--red)",True)}</g>
      <path d="M841 478H931L922 517H850Z" fill="var(--ochre)"/>
      <path d="{weave}M845 485H927M847 492H926M848 499H925M850 506H923M852 512H921" stroke="#5d351a" stroke-width="1.8"/>
      <rect x="838" y="474" width="95" height="6" rx="3" fill="var(--gold)" stroke-width="2"/>
      <g transform="translate(854 487) rotate(-4 30 10)">
        <path d="M0 10L7 1H61V20H7Z" fill="#FFFBF2" stroke-width="1.6"/>
        <circle cx="7" cy="10" r="2" fill="#ae6139" stroke-width="1"/>
        <text class="label" style="transform-origin:35px 10px" x="35" y="15" font-family="Georgia,serif" text-anchor="middle" fill="var(--edge)" stroke="none" font-size="{min(14,78/len(label)):.1f}" font-weight="bold">{label}</text>
      </g>
      {pulley}
      {leg("near")}
      {courier(night)}
    </g></g></g></g></g>"""


def render(days, dispatch, theme):
    night = theme == "night"
    palette = ("#1E242B", "#1E242B", "#F6C468", "#D9963A", "#395B73", "#E26D56", "#6D9880", "#8B949E") if night else (
        "#1E242B", "#1E242B", "#E0A354", "#C8873B", "#2C4759", "#C95842", "#6E947D", "#636E7B")
    names = ("ink", "edge", "gold", "ochre", "navy", "red", "sage", "muted")
    colors = ";".join(f"--{name}:{color}" for name, color in zip(names, palette))
    plate = Path(__file__).resolve().parents[1] / "assets" / "src" / f"pelican-{theme}.jpg"
    backdrop = base64.b64encode(plate.read_bytes()).decode("ascii")
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="16 6 1568 636" role="img" aria-labelledby="caption" style="{colors}">
    <title id="caption">The Pelican Delivery Service · {days[0][0]} · {days[-1][0]} · {sum(n for _, n in days):,} GitHub contributions</title>
    <g fill="none" stroke="var(--ink)" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round">
      <image id="stage" width="1600" height="666" href="data:image/jpeg;base64,{backdrop}"/>
      {rack(days, night)}
      {power() if night else ""}
      {ledger(days, dispatch, night)}
      {ground()}
      {machinery(night, dispatch)}
    </g>
</svg>
""".encode("utf-8")
    ElementTree.fromstring(svg)
    if len(svg) > 300_000:
        raise ValueError(f"{theme} exceeds the 300 KB budget")
    return svg


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-json", type=Path, help="Saved calendar. Disables network access.")
    parser.add_argument("--dispatch-json", type=Path, help="Saved dispatch with repo, sha and date.")
    parser.add_argument("--output-dir", type=Path, default=Path("assets"))
    args = parser.parse_args()
    days = load_days(args.input_json)
    dispatch = load_dispatch(args.dispatch_json, args.input_json is not None)
    print(f"{days[0][0]} to {days[-1][0]}: {sum(n for _, n in days)} contributions, {sum(bool(n) for _, n in days)} active days, {dispatch}")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    for theme in ("day", "night"):
        svg = render(days, dispatch, theme)
        path = args.output_dir / f"pelican-{theme}.svg"
        path.write_bytes(svg)
        print(f"{path}: {len(svg)} bytes")


if __name__ == "__main__":
    main()
