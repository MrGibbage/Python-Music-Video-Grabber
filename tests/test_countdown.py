from datetime import UTC, datetime, timedelta

from music_video_grabber.config import Settings
from music_video_grabber.countdown import EASTERN, Play, find_countdown, weekend_for
from music_video_grabber.db import Database
from music_video_grabber.jobs import JobProcessor
from music_video_grabber.providers import StationTrack

SAT = datetime(2026, 11, 21, tzinfo=EASTERN)
CHART = [f"Song {n:02d}" for n in range(18, 0, -1)]  # aired #18 first, #1 last


def airing(start, before, songs, after, gap=3.5):
    """Plays (oldest first) starting at ``start``: lead-in, songs, trailing songs."""
    plays, t = [], start
    for title in [*before, *songs, *after]:
        plays.append(Play(t, "Band", title))
        t += timedelta(minutes=gap)
    return plays


def sat(hour, minute):
    return SAT.replace(hour=hour, minute=minute)


def test_countdown_is_the_run_both_airings_share():
    original = airing(sat(12, 45), ["Pre A", "Pre B", "Pre C", "Pre D"], CHART, ["Post A"])
    replay = airing(sat(17, 45), ["Other A", "Other B", "Other C", "Other D"], CHART, ["Other E"])
    match = find_countdown(original, replay)
    assert match.found and match.matched == 18
    assert [p.title for p in match.plays] == CHART
    assert match.plays[0].played_at == sat(12, 45) + timedelta(minutes=14)  # Saturday times


def test_number_one_debut_and_new_entries_need_no_history():
    chart = ["Brand New Single", *CHART[1:]]  # a debut anywhere changes nothing
    original = airing(sat(12, 45), ["Pre"], chart, ["Post"])
    replay = airing(sat(17, 45), ["Other"], chart, ["Other 2"])
    assert find_countdown(original, replay).found


def test_special_show_instead_of_countdown_aborts():
    original = airing(sat(12, 45), ["Pre"], CHART, ["Post"])
    interview = airing(sat(17, 45), ["Talk"], CHART[:9] + ["Interview clip"] + CHART[10:], [])
    match = find_countdown(original, interview)
    assert not match.found and match.matched < 18


def test_a_shared_neighbour_making_the_run_too_long_aborts():
    original = airing(sat(12, 45), ["Same lead-in"], CHART, ["Post"])
    replay = airing(sat(17, 45), ["Same lead-in"], CHART, ["Other"])
    match = find_countdown(original, replay)
    assert match.matched == 19 and not match.found


def test_weekend_boundaries():
    assert weekend_for(sat(11, 59)).saturday.isoformat() == "2026-11-14"
    assert weekend_for(sat(19, 30)).saturday.isoformat() == "2026-11-21"
    monday = datetime(2026, 11, 23, 16, 30, tzinfo=EASTERN)
    weekend = weekend_for(monday)
    assert weekend.saturday.isoformat() == "2026-11-21"
    assert weekend.is_final_attempt(monday)
    assert not weekend.is_final_attempt(datetime(2026, 11, 22, 23, 30, tzinfo=EASTERN))
    # A run during the Saturday airing has no replay window yet.
    assert weekend.replay_window(sat(14, 30)) is None
    start, _ = weekend.replay_window(sat(19, 30))
    assert start == sat(16, 30)


# --- the run itself -------------------------------------------------------


class HistoryXm:
    def __init__(self, original, replay):
        self.windows = {"original": original, "replay": replay}

    def history(self, station, start, end):
        plays = self.windows["original" if start.astimezone(EASTERN).hour == 12 else "replay"]
        return [
            StationTrack(
                f"id-{p.title}", p.title, p.artist, p.played_at.astimezone(UTC).isoformat()
            )
            for p in plays
            if start <= p.played_at <= end
        ]


class NoSpotify:
    def release_year(self, title, artist):
        return None


class NoYouTube:
    def search(self, title, artist):
        return []


class RecordingNotifier:
    def __init__(self):
        self.sent = []
        self.messages = []

    def send(self, subject, body, html=None, to=None):
        self.sent.append((subject, body))
        self.messages.append({"subject": subject, "body": body, "html": html, "to": to})
        return True


def run_countdown(tmp_path, original, replay, now, db=None, **settings):
    db = db or Database(tmp_path / "app.db")
    db.initialize()
    proc = JobProcessor(Settings(media_dir=tmp_path, still_image_checks=0, **settings), db)
    proc.xm = HistoryXm(original, replay)
    proc.spotify, proc.youtube = NoSpotify(), NoYouTube()
    proc.notifier = RecordingNotifier()
    proc.now = lambda: now
    run_id = db.create_run("altnation", mode="countdown")
    job = db.claim_job()
    proc.process(job)
    db.finish_job(job["id"])
    proc.maybe_finalize_run(run_id)
    return db, proc, db.one("SELECT * FROM runs WHERE id=?", (run_id,))


def test_confirmed_countdown_is_saved_with_number_one_first(tmp_path):
    original = airing(sat(12, 45), ["Pre A", "Pre B", "Pre C", "Pre D"], CHART, ["Post A"])
    replay = airing(sat(17, 45), ["X", "Y", "Z", "W"], CHART, ["V"])
    db, proc, run = run_countdown(tmp_path, original, replay, sat(19, 30))
    chart = db.one("SELECT * FROM charts WHERE run_id=?", (run["id"],))
    assert chart["source"] == "xmplaylist_countdown"
    ranks = db.query("SELECT rank, title FROM chart_entries WHERE chart_id=? ORDER BY rank",
                     (chart["id"],))
    assert ranks[0] == {"rank": 1, "title": "Song 01"}
    assert ranks[-1] == {"rank": 18, "title": "Song 18"}
    windows = db.query("SELECT label FROM station_play_windows WHERE run_id=?", (run["id"],))
    assert {w["label"] for w in windows} == {"countdown_original", "countdown_replay"}

    # The next scheduled attempt that weekend skips quietly.
    _, proc2, run2 = run_countdown(tmp_path, original, replay, sat(23, 30), db=db)
    assert run2["status"] == "skipped"
    assert proc2.notifier.sent == []


def test_unaligned_airings_abort_and_notify(tmp_path):
    original = airing(sat(12, 45), ["Pre"], CHART, ["Post"])
    special = airing(sat(17, 45), ["Talk"], ["Interview"] * 3 + CHART[:6], [])
    db, proc, run = run_countdown(tmp_path, original, special, sat(19, 30))
    assert run["status"] == "aborted"
    assert db.one("SELECT COUNT(*) n FROM charts")["n"] == 0
    subject, body = proc.notifier.sent[0]
    assert "not confirmed" in subject
    assert "try again after the next replay: Sun Nov 22, 04:30 ET." in body


def test_last_attempt_says_so(tmp_path):
    original = airing(sat(12, 45), ["Pre"], CHART, ["Post"])
    monday = datetime(2026, 11, 23, 16, 30, tzinfo=EASTERN)
    special = airing(monday - timedelta(hours=1, minutes=30), ["Talk"], CHART[:5], [])
    _, proc, run = run_countdown(tmp_path, original, special, monday)
    assert run["status"] == "aborted"
    assert "last replay this weekend" in proc.notifier.sent[0][1]


def test_public_archive_has_confirmed_weeks_only(tmp_path):
    from music_video_grabber.publish import render_top18_html

    db = Database(tmp_path / "app.db")
    db.initialize()

    def chart(run_id, as_of, source, titles):
        db.create_run("altnation")
        db.save_chart(
            run_id=run_id, station="altnation", source=source, as_of=as_of,
            entries=[{"rank": i, "source_track_id": "", "title": t, "artist": "Band <&>",
                      "played_at": as_of} for i, t in enumerate(titles, 1)],
        )

    chart(1, "2026-10-24T18:03:00+00:00", "xmplaylist_recent_plays", ["Old Capture"])
    chart(2, "2026-10-31T18:06:00+00:00", "xmplaylist_countdown", ["A", "B", "C"])
    chart(3, "2026-11-07T19:05:00+00:00", "xmplaylist_countdown", ["B", "A", "D"])
    html = render_top18_html(db)
    assert "Old Capture" not in html
    assert "Week of November 7, 2026" in html and "Week of October 31, 2026" in html
    assert "Band &lt;&amp;&gt;" in html
    assert '<span class="up">▲1</span>' in html  # B: 2 -> 1
    assert '<span class="down">▼1</span>' in html  # A: 1 -> 2
    assert '<span class="new">NEW</span>' in html  # D
    assert html == render_top18_html(db)  # stable, so unchanged weeks never commit



def test_public_archive_lists_year_end_countdowns_in_their_own_section(tmp_path):
    from music_video_grabber.publish import render_top18_html

    db = Database(tmp_path / "app.db")
    db.initialize()

    def chart(as_of, source, titles):
        run_id = db.create_run("altnation")
        db.save_chart(
            run_id=run_id, station="altnation", source=source, as_of=as_of,
            entries=[{"rank": i, "source_track_id": "", "title": t, "artist": "Band",
                      "played_at": as_of} for i, t in enumerate(titles, 1)],
        )

    chart("2026-11-28T19:05:00+00:00", "xmplaylist_countdown", ["A", "B"])
    chart("2026-12-05T19:05:00+00:00", "xmplaylist_countdown", ["B", "A"])
    chart("2026-12-12T20:18:00+00:00", "xmplaylist_yearend", ["Song Of The Year", "B", "A"])
    html = render_top18_html(db)

    assert '<h2 id="year-end">Year-end countdowns</h2>' in html
    assert '<section id="year-end-2026"><h3>Top 3 Songs of 2026</h3>' in html
    assert html.count('href="#year-end-2026"') == 2  # intro link + note in the weekly list
    assert "Week of December 12, 2026: no Top 18" in html
    assert "Week of December 12, 2026</h2>" not in html  # not rendered as a week
    # The weekly list stays first and its Move ignores the special.
    assert html.index("Week of December 5, 2026") < html.index('id="year-end"')
    assert html.count('<span class="up">▲1</span>') == 1  # B: 2 -> 1 on 12-05 only
    year_end = html[html.index('id="year-end"'):]
    assert "<th>Move</th>" not in year_end
    assert html == render_top18_html(db)

# --- weekly report and problem messages -------------------------------------


def test_next_attempt_follows_the_cron_schedule():
    weekend = weekend_for(sat(19, 30))
    assert weekend.next_attempt(sat(19, 30)) == datetime(2026, 11, 22, 4, 30, tzinfo=EASTERN)
    assert weekend.next_attempt(sat(19, 29)) == sat(19, 30)
    monday = datetime(2026, 11, 23, 16, 30, tzinfo=EASTERN)
    assert weekend.next_attempt(monday) is None


def test_processed_week_is_emailed_as_html_and_nothing_goes_to_telegram(tmp_path):
    original = airing(sat(12, 45), ["Pre"], CHART, ["Post"])
    replay = airing(sat(17, 45), ["Other"], CHART, ["Other 2"])
    _, proc, run = run_countdown(
        tmp_path, original, replay, sat(19, 30), report_to="report@mailrise.xyz"
    )
    assert run["status"] == "needs_review"  # NoYouTube: every song needs review
    [message] = proc.notifier.messages
    assert message["to"] == "report@mailrise.xyz"
    assert message["subject"].startswith("Alt Nation Top 18 · Nov 21: 0 new videos, 18 to review")
    html = message["html"]
    assert "Music Video Grabber" in html and "Latest run result" in html
    assert "#1</td>" in html and "#18</td>" in html and "Needs review" in html
    assert "Review in MVG" in html
    assert " 1. Band — Song 01" in message["body"]


def test_without_a_report_target_the_summary_stays_on_telegram(tmp_path):
    original = airing(sat(12, 45), ["Pre"], CHART, ["Post"])
    replay = airing(sat(17, 45), ["Other"], CHART, ["Other 2"])
    _, proc, _ = run_countdown(tmp_path, original, replay, sat(19, 30))
    [message] = proc.notifier.messages
    assert message["to"] is None and message["html"] is None
    assert "plays: needs_review" in message["subject"]


class BrokenXm:
    def history(self, station, start, end):
        raise RuntimeError("400 Client Error: Bad Request")


def test_failed_discovery_says_when_the_next_try_is(tmp_path):
    db = Database(tmp_path / "app.db")
    db.initialize()
    proc = JobProcessor(
        Settings(media_dir=tmp_path, still_image_checks=0, report_to="report@mailrise.xyz"), db
    )
    proc.xm, proc.notifier = BrokenXm(), RecordingNotifier()
    proc.now = lambda: sat(19, 30)
    run_id = db.create_run("altnation", mode="countdown")
    job = db.claim_job()
    job["attempts"] = job["max_attempts"]  # out of retries
    try:
        proc.process(job)
    except RuntimeError as error:
        db.fail_job(job, str(error))
    proc.maybe_finalize_run(run_id)
    [message] = proc.notifier.messages
    assert message["subject"] == "altnation Top 18 run failed"
    assert message["to"] is None  # Telegram, not the report email
    assert "400 Client Error" in message["body"]
    assert "try again after the next replay: Sun Nov 22, 04:30 ET." in message["body"]


def test_failed_downloads_add_a_telegram_alongside_the_email(tmp_path):
    original = airing(sat(12, 45), ["Pre"], CHART, ["Post"])
    replay = airing(sat(17, 45), ["Other"], CHART, ["Other 2"])
    db, proc, run = run_countdown(
        tmp_path, original, replay, sat(19, 30), report_to="report@mailrise.xyz"
    )
    track = db.one("SELECT id FROM tracks WHERE title='Song 01'")
    job_id = db.enqueue("download", {"track_id": track["id"]}, run_id=run["id"])
    with db.connect() as conn:
        conn.execute(
            "UPDATE jobs SET status='failed', error='HTTP Error 403' WHERE id=?", (job_id,)
        )
    proc.notifier = RecordingNotifier()
    proc.maybe_finalize_run(run["id"])
    email, telegram = proc.notifier.messages
    assert email["to"] == "report@mailrise.xyz" and "1 failed" in email["subject"]
    assert "Band — Song 01: HTTP Error 403" in email["html"]
    assert telegram["to"] is None and "1 job(s) failed" in telegram["subject"]
    assert "won't retry these" in telegram["body"]


# --- the studio sessions special ---------------------------------------------


def test_sessions_special_is_saved_without_a_video_search(tmp_path):
    sessions = [f"{title} EXCLUSIVE" for title in CHART]
    sessions[8] += " (cover)"
    original = airing(sat(12, 45), ["Pre"], sessions, ["Post"])
    replay = airing(sat(17, 45), ["Other"], sessions, ["Other 2"])
    db, proc, run = run_countdown(
        tmp_path, original, replay, sat(19, 30), report_to="report@mailrise.xyz"
    )
    assert run["status"] == "succeeded"
    assert db.one("SELECT source FROM charts")["source"] == "xmplaylist_sessions"
    assert db.one("SELECT COUNT(*) n FROM tracks")["n"] == 0
    [message] = proc.notifier.messages
    assert message["to"] == "report@mailrise.xyz"
    assert "studio sessions special" in message["subject"]
    assert " 1. Band — Song 01\n" in message["body"]

    # The special counts as this weekend's show, so later attempts skip it.
    _, proc2, run2 = run_countdown(tmp_path, original, replay, sat(23, 30), db=db)
    assert run2["status"] == "skipped" and proc2.notifier.sent == []


def test_a_single_session_in_a_regular_top_18_changes_nothing(tmp_path):
    chart = [*CHART[:-1], "Song 01 EXCLUSIVE"]
    original = airing(sat(12, 45), ["Pre"], chart, ["Post"])
    replay = airing(sat(17, 45), ["Other"], chart, ["Other 2"])
    db, _, _ = run_countdown(tmp_path, original, replay, sat(19, 30))
    assert db.one("SELECT source FROM charts")["source"] == "xmplaylist_countdown"
    assert db.one("SELECT COUNT(*) n FROM tracks")["n"] == 18


def test_a_version_sharing_the_originals_id_gets_its_own_track(tmp_path):
    db = Database(tmp_path / "app.db")
    db.initialize()
    proc = JobProcessor(Settings(media_dir=tmp_path), db)
    played = "2026-12-26T19:06:43+00:00"
    original = proc._upsert_track("altnation", StationTrack("ID-1", "Song", "Band", played))
    session = StationTrack("ID-1", "Song EXCLUSIVE", "Band", played)
    version = proc._upsert_track("altnation", session)
    assert version != original
    assert proc._upsert_track("altnation", session) == version  # and again on a later run
    ids = {t["id"]: t["source_track_id"] for t in db.query("SELECT * FROM tracks")}
    assert ids == {original: "ID-1", version: None}


def test_public_archive_names_the_sessions_special(tmp_path):
    from music_video_grabber.publish import render_top18_html

    db = Database(tmp_path / "app.db")
    db.initialize()
    for as_of, source, title in (
        ("2026-12-05T19:05:00+00:00", "xmplaylist_countdown", "A"),
        ("2026-12-12T20:18:00+00:00", "xmplaylist_yearend", "B"),
        ("2026-12-26T19:06:00+00:00", "xmplaylist_sessions", "C EXCLUSIVE (cover)"),
    ):
        db.save_chart(
            run_id=db.create_run("altnation"), station="altnation", source=source, as_of=as_of,
            entries=[{"rank": 1, "source_track_id": "", "title": title, "artist": "Band",
                      "played_at": as_of}],
        )
    html = render_top18_html(db)
    assert '<section id="sessions-2026"><h3>Top 1 Sessions of 2026</h3>' in html
    assert '<details id="year-end-2026"><summary>Top 1 Songs of 2026</summary>' in html
    assert html.count('href="#sessions-2026"') == 2
    assert "Week of December 26, 2026: no Top 18" in html
    assert "<td>C (cover)</td>" in html and "EXCLUSIVE" not in html
    assert "1 confirmed week since" in html
