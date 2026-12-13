"""The weekly Top 18 email: the dashboard's "Latest run result" and "Top 18
history" views, rebuilt as an HTML email.

Email clients drop most CSS (no variables, no gradients, <style> often
stripped), so every style is inline and the layout is tables. The colours are
the dashboard's own.
"""

from __future__ import annotations

from datetime import datetime
from html import escape
from typing import Any

from .countdown import EASTERN
from .db import Database
from .text import canonical_track_key

BG, PANEL, LINE, INK, MUTED = "#0b1020", "#151d32", "#283651", "#f5f7ff", "#91a0bd"
CYAN, AMBER, RED, GREEN, CELL = "#42d7dc", "#ffca62", "#ff7185", "#7ee2a8", "#0e1628"
FONT = "font-family:system-ui,-apple-system,'Segoe UI',Roboto,sans-serif"

# Same buckets and labels as the dashboard's PLAY_STATUS.
PLAY_STATUS = {
    "imported": ("owned", "Already had"),
    "published": ("owned", "Downloaded by MVG"),
    "review": ("review", "Needs review"),
    "matching": ("review", "Needs review"),
    "discovered": ("review", "Needs review"),
    "queued": ("queued", "Downloading"),
    "downloading": ("queued", "Downloading"),
    "dismissed": ("dismissed", "Dismissed"),
    "ignored": ("ignored", "Not for me"),
    "failed": ("failed", "Failed"),
}
PILL = {
    "owned": f"color:{GREEN};background:#123524;",
    "review": f"color:{AMBER};background:#3a2d12;",
    "queued": f"color:{CYAN};background:#0f3036;",
    "dismissed": f"color:{MUTED};background:#222b40;",
    "ignored": f"color:{RED};background:#3a1822;",
    "failed": f"color:{RED};background:#3a1822;",
    "new": f"color:{MUTED};background:transparent;border:1px solid #35415d;",
}


def enrich_chart(db: Database, chart: dict) -> dict:
    """Add what MVG has done with each song, and its rank the week before.

    "The week before" is a chart from the same source, so a one-off special
    (e.g. the year-end Top 36, source ``xmplaylist_yearend``) never becomes the
    weekly countdown's comparison point, and vice versa."""
    previous = db.one(
        """SELECT id, as_of FROM charts WHERE station=? AND source=? AND id<>?
           AND datetime(as_of) BETWEEN datetime(?, '-9 days') AND datetime(?, '-5 days')
           ORDER BY as_of DESC LIMIT 1""",
        (chart["station"], chart["source"], chart["id"], chart["as_of"], chart["as_of"]),
    )
    last_week: dict[str, int] = {}
    if previous:
        for row in db.query(
            "SELECT rank, artist, title FROM chart_entries WHERE chart_id=?", (previous["id"],)
        ):
            last_week[canonical_track_key(row["artist"], row["title"])] = row["rank"]
    chart["previous_chart_id"] = previous["id"] if previous else None
    for entry in chart["entries"]:
        key = canonical_track_key(entry["artist"], entry["title"])
        track = db.one("SELECT id, status FROM tracks WHERE canonical_key=?", (key,))
        entry["track_id"] = track["id"] if track else None
        entry["track_status"] = track["status"] if track else None
        entry["last_week_rank"] = last_week.get(key)
    return chart


def _pill(kind: str, label: str) -> str:
    return (
        f'<span style="display:inline-block;padding:1px 9px;border-radius:999px;'
        f'font-size:12px;font-weight:700;white-space:nowrap;{PILL[kind]}">{escape(label)}</span>'
    )


def _move(entry: dict, has_previous: bool) -> str:
    last = entry.get("last_week_rank")
    if last is None:
        return _pill("new", "NEW") if has_previous else f'<span style="color:{MUTED}">–</span>'
    delta = last - entry["rank"]
    if delta > 0:
        return f'<span style="color:{GREEN}">▲{delta}</span>'
    if delta < 0:
        return f'<span style="color:{RED}">▼{-delta}</span>'
    return f'<span style="color:{MUTED}">=</span>'


def _panel(title: str, inner: str) -> str:
    return (
        f'<tr><td style="padding:0 0 18px">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="background:{PANEL};border:1px solid {LINE};border-radius:18px">'
        f'<tr><td style="padding:20px">'
        f'<div style="margin:0 0 12px;font-size:14px;font-weight:700;text-transform:uppercase;'
        f'letter-spacing:2px;color:{CYAN}">{escape(title)}</div>{inner}'
        f"</td></tr></table></td></tr>"
    )


def _stats(stats: list[tuple[int, str, str]]) -> str:
    cells = "".join(
        f'<td width="25%" style="padding:4px"><table role="presentation" width="100%" '
        f'cellpadding="0" cellspacing="0" style="background:{CELL};border-radius:12px">'
        f'<tr><td style="padding:12px 14px"><div style="font-size:26px;font-weight:700;'
        f'color:{colour}">{value}</div><div style="font-size:13px;color:{MUTED}">'
        f"{escape(label)}</div></td></tr></table></td>"
        for value, label, colour in stats
    )
    return (
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="margin:0 -4px"><tr>{cells}</tr></table>'
    )


def _list(label: str, items: list[str]) -> str:
    if not items:
        return ""
    lines = "<br>".join(escape(item) for item in items)
    return (
        f'<p style="margin:14px 0 0;color:{INK};font-size:15px;line-height:1.5">'
        f"<strong>{escape(label)}</strong><br>{lines}</p>"
    )


def render_week_report(
    db: Database,
    run: dict,
    summary: dict[str, Any],
    downloaded: list[dict],
    failed_jobs: list[dict],
    dashboard_url: str,
) -> tuple[str, str, str]:
    """(subject, plain text, html) for one processed countdown run."""
    chart = db.one("SELECT * FROM charts WHERE run_id=?", (run["id"],))
    entries: list[dict] = []
    if chart:
        chart["entries"] = db.query(
            "SELECT * FROM chart_entries WHERE chart_id=? ORDER BY rank", (chart["id"],)
        )
        chart = enrich_chart(db, chart)
        entries = chart["entries"]
    info = summary.get("countdown") or {}
    saturday = (
        datetime.fromisoformat(info["weekend"]) if info.get("weekend")
        else datetime.fromisoformat(run["requested_at"]).astimezone(EASTERN)
    )
    week = f"{saturday:%B} {saturday.day}, {saturday.year}"
    review = summary.get("review_tracks") or []
    owned = summary.get("already_owned", 0)
    got = [f"{d['artist']} — {d['title']}" for d in downloaded]
    failures = [f"{j['label']}: {j['error'] or 'failed'}" for j in failed_jobs]
    number_one = entries[0] if entries else None

    parts = [f"{len(got)} new video{'' if len(got) == 1 else 's'}"]
    if review:
        parts.append(f"{len(review)} to review")
    if failures:
        parts.append(f"{len(failures)} failed")
    subject = f"Alt Nation Top 18 · {saturday:%b} {saturday.day}: {', '.join(parts)}"

    confirmed = (
        f"Confirmed: Saturday {info['first_song_et']}–{info['number_one_et']} ET matched "
        f"the replay {info['replay_window']}."
        if info.get("first_song_et") else ""
    )

    # Plain-text alternative (also what a text-only client shows).
    text = [f"Alt Nation Top 18 — week of {week}", confirmed, ""]
    text += [f"Downloaded automatically: {len(got)}", f"Already owned: {owned}",
             f"Needs review: {len(review)}", f"Failed jobs: {len(failures)}", ""]
    for label, items in (("Downloaded", got), ("Needs review", review), ("Failed", failures)):
        if items:
            text += [f"{label}:", *[f"- {i}" for i in items], ""]
    for e in entries:
        kind_label = PLAY_STATUS.get(e["track_status"] or "", ("new", "Not seen yet"))[1]
        text.append(f"{e['rank']:>2}. {e['artist']} — {e['title']}  [{kind_label}]")
    text += ["", f"Review: {dashboard_url}", f"Run {run['id']}"]

    # HTML
    has_previous = bool(chart and chart.get("previous_chart_id"))
    rows = []
    for e in entries:
        kind, label = PLAY_STATUS.get(e["track_status"] or "", ("new", "Not seen yet"))
        faded = "opacity:.7;" if kind == "owned" else ""
        strike = "text-decoration:line-through;" if kind == "ignored" else ""
        tone = MUTED if kind in {"ignored", "dismissed"} else INK
        edge = f"box-shadow:inset 3px 0 {AMBER};" if kind == "review" else ""
        td = f"padding:9px 6px;border-bottom:1px solid #27334a;color:{tone};{faded}"
        rows.append(
            f'<tr><td style="{td}{edge}font-weight:700">#{e["rank"]}</td>'
            f'<td style="{td}white-space:nowrap">{_move(e, has_previous)}</td>'
            f'<td style="{td}{strike}">{escape(e["artist"])}</td>'
            f'<td style="{td}{strike}">{escape(e["title"])}</td>'
            f'<td style="{td}">{_pill(kind, label)}</td></tr>'
        )
    th = (f"text-align:left;padding:8px 6px;border-bottom:1px solid #27334a;color:{MUTED};"
          f"font-size:11px;text-transform:uppercase;letter-spacing:1.5px;font-weight:600")
    table = (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="border-collapse:collapse;font-size:14px"><tr>'
        + "".join(f'<th style="{th}">{h}</th>' for h in ("Rank", "Move", "Artist", "Song", "MVG"))
        + f'</tr>{"".join(rows)}</table>'
    ) if rows else f'<p style="color:{MUTED}">No chart was saved for this run.</p>'
    chart_note = (
        f'<p style="margin:0 0 10px;color:{MUTED};font-size:13px">{escape(confirmed)}'
        + ("" if has_previous else " No chart the week before to compare.")
        + "</p>"
    )

    result_line = (
        f'<p style="margin:0 0 12px;color:{MUTED};font-size:14px"><strong style="color:{INK}">'
        f'Run {run["id"]}</strong> · {escape(run["station"])} · {len(entries)} plays · '
        f'{escape(run["status"])}</p>'
    )
    highlight = (
        f'<p style="margin:16px 0 0;color:{MUTED};font-size:14px">#1 this week: '
        f'<strong style="color:{INK}">{escape(number_one["artist"])} — '
        f'{escape(number_one["title"])}</strong></p>'
        if number_one else ""
    )
    result = (
        result_line
        + _stats([
            (len(got), "Downloaded automatically", INK),
            (owned, "Already owned", INK),
            (len(review), "Needs review", AMBER if review else INK),
            (len(failures), "Failed jobs", RED if failures else INK),
        ])
        + _list("Downloaded automatically", got)
        + _list("Needs review", review)
        + _list("Failed", failures)
        + highlight
    )
    button = (
        f'<a href="{escape(dashboard_url)}" style="display:inline-block;background:{CYAN};'
        f'color:#071016;font-weight:700;text-decoration:none;border-radius:10px;'
        f'padding:10px 16px">{"Review in MVG" if review else "Open MVG"}</a>'
    )
    html = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark"><meta name="supported-color-schemes" content="dark">
<title>{escape(subject)}</title></head>
<body style="margin:0;padding:0;background:{BG};{FONT};color:{INK}">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" bgcolor="{BG}"
 style="background:{BG}">
<tr><td align="center" style="padding:28px 12px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:680px">
<tr><td style="padding:0 0 20px">
<div style="font-size:34px;font-weight:800;letter-spacing:-1.5px;line-height:1.05;
 color:{INK}">Music Video Grabber</div>
<div style="margin-top:6px;color:{MUTED};font-size:15px">Alt Nation Top 18 ·
 week of {escape(week)}</div>
</td></tr>
{_panel("Latest run result", result)}
{_panel("Top 18", chart_note + table)}
<tr><td style="padding:4px 0 0">{button}</td></tr>
</table></td></tr></table></body></html>"""
    return subject, "\n".join(text), html
