"""The dashboard's frame: three places in a dock, the matchmaking screens, an
icon sprite that renders, and the Calendar route that still serves the API."""

import asyncio
import re
import shutil
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tests.test_dashboard_signals import client  # noqa: F401  (fixture)
from sellbird.state import StateManager

WEB = Path(__file__).resolve().parent.parent / "sellbird" / "web"
# Matchmaking-only dashboard. Legacy screens removed; security infra intact.
PLACES = ["outbound", "inbound", "setup"]
MATCHMAKING_SCREENS = ["deals", "inbox", "setup", "hosted", "controls", "help"]


def _screens() -> dict:
    src = (WEB / "app.js").read_text(encoding="utf-8")
    block = src.split("const SCREENS = {", 1)[1].split("};", 1)[0]
    return {m.group(1): m.group(2) for m in re.finditer(r"^\s*(\w+):\s*\{place: '(\w+)'", block, re.M)}


def test_the_dock_is_matchmaking_only_and_no_sidebar():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert re.findall(r'class="navitem[^"]*" data-place="(\w+)"', html) == PLACES
    assert "<aside" not in html and 'class="sidebar"' not in html


def test_only_matchmaking_screens_remain():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    screens = _screens()
    assert sorted(screens) == sorted(MATCHMAKING_SCREENS)
    assert set(screens.values()) == set(PLACES)
    for screen in screens:   # nothing in the table points at a section that isn't there
        assert f'<div id="{screen}" class="section' in html, screen
    for legacy in ("today", "outbox", "conversations", "campaigns", "discover", "signals",
                   "social", "leads", "texts", "mentions", "prospects", "companies",
                   "calendar", "numbers", "usage", "company", "inboxes", "settings",
                   "agent", "suite", "activity", "events", "texting", "records",
                   "neveremail", "limits", "person"):
        assert legacy not in screens, legacy


def test_hosted_variables_is_a_setup_screen():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    src = (WEB / "app.js").read_text(encoding="utf-8")
    assert '<div id="hosted" class="section' in html
    assert _screens().get("hosted") == "setup"
    assert "async function loadHosted()" in src
    assert "async function saveHosted()" in src
    assert "/api/settings/hosted" in src
    assert "row('hosted'," in src


def test_the_logo_is_the_signature_file_not_typed_text(client):
    html = client.get("/").text
    assert "<span>sellbird</span>" not in html
    assert 'class="logo"' in html
    svg = client.get("/static/sellbird-signature.svg")
    assert svg.status_code == 200 and svg.headers["content-type"].startswith("image/svg+xml")
    assert "sellbird-signature.svg" in client.get("/static/app.css").text


def test_the_layout_sizes_to_its_own_frame():
    css = (WEB / "app.css").read_text(encoding="utf-8")
    assert "container: app / inline-size" in css
    assert css.count("@container app (max-width") >= 8
    # Window-width rules are left only for the dialog, which lives outside the frame.
    window_rules = re.findall(r"@media \(max-width: \d+px\) \{ (\S+)", css)
    assert set(window_rules) <= {".modal-stats", ".provider-picks"}
    assert "#1D4ED8" not in css and "#244B62" in css   # Pale Harbor, not the old blue


def test_a_screen_fragment_survives_and_a_token_fragment_does_not():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    script = r'''
const fs = require('fs'), vm = require('vm');
const run = hash => {
  const replaced = [];
  const store = {};
  global.window = {location: {hash, pathname: '/', search: '', origin: 'http://127.0.0.1:5555'}};
  global.history = {replaceState: (a, b, url) => replaced.push(url)};
  global.sessionStorage = {getItem: k => store[k] || null, setItem: (k, v) => { store[k] = v; }, removeItem: k => delete store[k]};
  vm.runInThisContext(fs.readFileSync(process.argv[1], 'utf8').replace(/^const /gm, 'var '));
  return {replaced, saved: Object.keys(store).length};
};
console.log(JSON.stringify([run('#outbox'), run('#token=' + 'T'.repeat(43))]));
'''
    out = subprocess.run([node, "-e", script, str(WEB / "auth.js")], capture_output=True, text=True,
                         check=True, timeout=30).stdout
    import json
    screen, token = json.loads(out)
    assert screen == {"replaced": [], "saved": 0}
    assert token == {"replaced": ["/"], "saved": 1}


def _sql(db, query, params=()):
    with sqlite3.connect(db) as conn:
        conn.execute(query, params)
    conn.close()


def test_calendar_counts_each_day_by_what_is_due(client):
    asyncio.run(StateManager(str(client.db_path)).init_db())
    today = datetime.now(timezone.utc).date()
    at = lambda n, hour=10: (today + timedelta(days=n)).isoformat() + f"T{hour:02d}:00:00"  # noqa: E731
    rows = [("o1", "pending_review", at(1), None), ("o2", "pending_review", at(1, 8), None),
            ("o3", "approved", at(1), None), ("o4", "sending", at(0), None),
            ("o5", "sent", at(-1), at(0, 9)), ("o6", "rejected", at(1), None),
            ("o7", "approved", at(30), None)]
    for i, (oid, status, send_at, sent_at) in enumerate(rows):
        _sql(client.db_path, "INSERT INTO outbox (id, prospect_id, step, to_email, status, send_at, sent_at) "
             "VALUES (?, 'p1', ?, 'a@example.com', ?, ?, ?)", (oid, i + 1, status, send_at, sent_at))
    _sql(client.db_path, "INSERT INTO prospects (id, first_name, last_name, company, status) "
         "VALUES ('p1', 'Avery', 'Example', 'Acme', 'meeting')")
    _sql(client.db_path, "INSERT INTO conversations (id, prospect_id, created_at) VALUES ('c1', 'p1', ?)", (at(0),))

    data = client.get(f"/api/calendar?start={today.isoformat()}&days=7").json()
    assert [d["date"] for d in data["days"]] == [(today + timedelta(days=n)).isoformat() for n in range(7)]
    first, second = data["days"][0], data["days"][1]
    assert (first["scheduled"], first["sent"], first["replies"], first["waiting"]) == (1, 1, 1, 0)
    assert (second["waiting"], second["scheduled"]) == (2, 1)      # rejected mail is not on the calendar
    assert second["first_waiting"].startswith(at(1, 8)[:13])        # the earliest one due
    assert sum(d["scheduled"] for d in data["days"]) == 2           # day 30 is outside the week
    assert [m["first_name"] for m in data["meetings"]] == ["Avery"]
    assert data["paused"] == ""


def test_calendar_days_follow_the_viewers_time_zone(client):
    asyncio.run(StateManager(str(client.db_path)).init_db())
    _sql(client.db_path, "INSERT INTO outbox (id, to_email, status, send_at) "
         "VALUES ('o1', 'a@example.com', 'approved', '2026-03-10T23:30:00')")
    utc = client.get("/api/calendar?start=2026-03-10&days=2").json()["days"]
    east = client.get("/api/calendar?start=2026-03-10&days=2&tz=120").json()["days"]
    assert [d["scheduled"] for d in utc] == [1, 0]
    assert [d["scheduled"] for d in east] == [0, 1]


def test_calendar_bounds_and_bad_dates(client):
    asyncio.run(StateManager(str(client.db_path)).init_db())
    assert len(client.get("/api/calendar?days=500").json()["days"]) == 42
    assert len(client.get("/api/calendar?days=0").json()["days"]) == 1
    assert client.get("/api/calendar?start=tomorrow").status_code == 400
    assert client.get("/api/calendar?days=x").status_code == 422


def test_the_dock_names_each_place_even_when_its_words_are_hidden():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    buttons = re.findall(r'<button type="button"[^>]*class="navitem[^>]*>', html)
    assert len(buttons) == len(PLACES) and all("aria-label=" in b for b in buttons)
    css = (WEB / "app.css").read_text(encoding="utf-8")
    assert "@container app (max-width: 460px)" in css and ".navitem .lbl { position: absolute" in css


def test_legacy_aliases_are_gone_but_security_and_identifiers_remain():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "inbox: 'conversations'" not in js
    assert "SCREEN_ALIASES = {}" in js
    # security infrastructure is NOT removed
    for needle in ("authFetch", "safeHref", "escHtml", "optOutPanel", "OPT_OUT_RULES",
                   "lockIfRefused", "showLock", "screenId", "showTab"):
        assert needle in js, needle
    assert "sellbird dashboard" in (WEB / "index.html").read_text(encoding="utf-8")


def test_the_visible_product_is_renamed_without_touching_cli_identifiers():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    css = (WEB / "app.css").read_text(encoding="utf-8")
    assert "<title>0XLOG SALVA</title>" in html
    assert '<span class="brandname">0XLOG SALVA</span>' in html
    assert ".brandname" in css
    assert "renameProductCopy" in js and "MutationObserver" in js
    # The rename is copy-only: commands, config names and localStorage keys stay put.
    for identifier in ("function startSellbird()", "function stopSellbird()",
                       "loadSellbirdStatus()", "sellbird.yaml", "'sellbird-theme'"):
        assert identifier in js
    assert "<code>sellbird dashboard</code>" in html


def test_the_deals_screen_shows_the_two_sided_pipeline():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert '<div id="deals" class="section' in html
    assert _screens()["deals"] == "outbound"
    assert "case 'deals': loadMatchmaking();" in js
    assert "api('/api/matchmaking/summary')" in js
    assert "READY_FOR_REVIEW_AND_SIGNING" in js


def test_matchmaking_summary_is_read_only_and_reports_both_sides(client):
    asyncio.run(StateManager(str(client.db_path)).init_db())
    empty = client.get("/api/matchmaking/summary").json()
    assert "error" not in empty, empty
    assert isinstance(empty["enabled"], bool) and isinstance(empty["autonomous"], bool)
    assert empty["agency_margin_pct"] >= 0
    assert empty["summary"] == {"brands": {}, "creators": {}, "confirmed_creators": 0, "matches": {}}
    assert (empty["brands"], empty["creators"], empty["matches"]) == ([], [], [])

    _sql(client.db_path, "INSERT INTO brands (id, name, domain, qualification_status) "
         "VALUES ('b1', 'Acme AI', 'acme.test', 'qualified')")
    _sql(client.db_path, "INSERT INTO creators (id, channel_name, rate_confirmed, outreach_status) "
         "VALUES ('k1', 'Ava Builds', 1, 'rate_confirmed')")
    _sql(client.db_path, "INSERT INTO matches (id, brand_id, brand_name, status) "
         "VALUES ('m1', 'b1', 'Acme AI', 'READY_FOR_REVIEW_AND_SIGNING')")

    data = client.get("/api/matchmaking/summary").json()
    assert data["summary"]["brands"] == {"qualified": 1}
    assert data["summary"]["creators"] == {"rate_confirmed": 1}
    assert data["summary"]["confirmed_creators"] == 1
    assert data["summary"]["matches"] == {"READY_FOR_REVIEW_AND_SIGNING": 1}
    assert data["brands"][0]["name"] == "Acme AI"
    assert data["creators"][0]["channel_name"] == "Ava Builds"
    assert data["matches"][0]["status"] == "READY_FOR_REVIEW_AND_SIGNING"
    assert client.get("/api/matchmaking/summary").json() == data  # a GET changes nothing


def test_stats_exposes_openai_compatible_calls(client):
    asyncio.run(StateManager(str(client.db_path)).init_db())
    data = client.get("/api/stats").json()
    assert "error" not in data, data
    assert isinstance(data["openai_compat_calls_today"], int)


def test_the_icon_sprite_is_back_so_every_icon_renders():
    """The rebuild dropped the <symbol> sprite, which left every icon() call
    rendering an empty <use>. The sprite is required, and every name the JS
    asks for must exist in it."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    css = (WEB / "app.css").read_text(encoding="utf-8")
    assert '<symbol id="i-check"' in html
    assert html.count("<symbol ") >= 30
    for name in sorted(set(re.findall(r"icon\('([a-z]+)'", js))):
        assert f'id="i-{name}"' in html, name
    assert "svg.icon" in css and "stroke:currentColor" in css


def test_the_engine_screen_is_styled_and_its_status_reads():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    css = (WEB / "app.css").read_text(encoding="utf-8")
    # The status block had no styles at all, and the poll swapped the dot onto
    # an unstyled `dot` class: both had to be fixed for the screen to read.
    for needle in (".status-big", ".status-meta", ".status-big .label",
                   ".label.running", ".label.stopped"):
        assert needle in css, needle
    assert "className = 'status-dot '" in js
    assert "className = 'dot '" not in js
    assert 'id="control-dot"' in html and 'id="control-label"' in html
    # The header status is a button that opens the Engine screen it describes.
    assert 'class="engine header-status" id="header-status"' in html
    assert 'onclick="goTab(\'controls\')"' in html


def test_the_inbox_screen_reads_the_real_api_shapes():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "async function loadInbox()" in js
    assert "case 'inbox': loadInbox();" in js
    for api_path in ("/api/outbox", "/api/conversations", "/api/inboxes"):
        assert f"api('{api_path}')" in js, api_path
    # Guessed shapes render an empty screen forever: the real ones are required.
    assert "outbox.sent" in js and "outbox.pending" in js and "outbox.approved" in js
    assert "boxData.inboxes" in js
    assert "c.thread" in js and "c.emails" in js      # the thread with the emails it answers
    assert "navCount('nav-inbound'" in js


def test_the_matchmaking_visuals_are_all_styled():
    css = (WEB / "app.css").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    for needle in (".stats {", ".sec {", ".empty {", ".convo-card", ".thread-msg.sent",
                   ".thread-email", ".nav-count:empty", "main.is-card", ".back {",
                   ".badge.t-good", ".badge.t-waiting", ".avatar"):
        assert needle in css, needle
    # The dock badges: deals ready to sign, replies waiting on a human.
    assert "navCount('nav-outbound', ready)" in js
    assert "navCount('nav-inbound', st.needs_human || 0)" in js
    assert ".nav-count:empty { display:none; }" in css
