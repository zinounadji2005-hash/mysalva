"""Focused coverage for the dual-sided matchmaking and deployment additions.

These tests are deliberately local: discovery providers, Telegram and the
OpenAI-compatible endpoint are all stubbed, so a test run never uses the web,
sends a message or spends an inference call.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
import pytest_asyncio

from sellbird.config import EnvConfig, MatchmakingConfig
from sellbird.models.matchmaking import BrandProfile, CreatorProfile, DealMatch
from sellbird.state import StateManager


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _config(**overrides) -> SimpleNamespace:
    return SimpleNamespace(matchmaking=MatchmakingConfig(**overrides))


def _env(**overrides) -> EnvConfig:
    return EnvConfig(**overrides)


def _brand(**overrides) -> BrandProfile:
    data = {
        "id": "brand-1",
        "name": "Acme AI",
        "domain": "acme.example",
        "category": "AI Productivity SaaS",
        "contact_email": "partners@acme.example",
        "budget_min_usd": 2000,
        "budget_max_usd": 5000,
        "qualification_status": "interested",
    }
    data.update(overrides)
    return BrandProfile(**data)


def _creator(**overrides) -> CreatorProfile:
    data = {
        "id": "creator-1",
        "channel_id": "UC-one",
        "channel_name": "AI Tools Review",
        "channel_url": "https://youtube.com/@aitoolsreview",
        "handle": "@aitoolsreview",
        "subscribers": 50_000,
        "avg_views": 5_000,
        "topic_fit_score": 90,
        "niche_tags": ["ai", "productivity", "saas"],
        "business_email": "business@aitoolsreview.example",
        "integration_rate_usd": 1_000,
        "rate_confirmed": True,
        "outreach_status": "rate_confirmed",
    }
    data.update(overrides)
    return CreatorProfile(**data)


@pytest_asyncio.fixture
async def state(tmp_path):
    manager = StateManager(str(tmp_path / "state.db"))
    await manager.init_db()
    return manager


@pytest.fixture
def sync_state(tmp_path):
    """For CLI commands, which own their own asyncio.run() loop."""
    async def build():
        manager = StateManager(str(tmp_path / "state.db"))
        await manager.init_db()
        return manager
    return asyncio.run(build())


class _FakeTelegramResult:
    def __init__(self, ok=True, message_id="42", error=""):
        self.ok = ok
        self.message_id = message_id
        self.error = error


def _fake_telegram_module(monkeypatch):
    """Patch the Telegram client used by both the matcher and the CLI."""
    from sellbird.integrations import telegram

    calls: list[dict] = []

    class FakeNotifier:
        @classmethod
        def from_env(cls, env=None):
            return cls()

        def is_configured(self) -> bool:
            return True

        async def send_match_alert(self, match, brand=None, creators=None):
            calls.append({"match": match, "brand": brand, "creators": creators})
            return _FakeTelegramResult()

        async def test_connection(self):
            calls.append({"test": True})
            return True, "fake"

    monkeypatch.setattr(telegram, "TelegramNotifier", FakeNotifier)
    return calls


@pytest.mark.asyncio
async def test_matchmaker_dry_run_previews_without_writing_pausing_or_sending(
    state, tmp_path, monkeypatch
):
    from sellbird.agents.matchmaker import Matchmaker

    path = Path(state.db_path)
    await state.upsert_brand(_brand())
    await state.upsert_creator(_creator())
    calls = _fake_telegram_module(monkeypatch)
    before = path.read_bytes()
    mtime = path.stat().st_mtime_ns
    reader = StateManager(str(path), read_only=True)

    result = await Matchmaker(
        reader, _config(enabled=True), _env(telegram_bot_token="t", telegram_chat_id="c")
    ).run(dry_run=True)

    assert result["matches_created"] == 0
    assert len(result["preview"]) == 1
    preview = result["preview"][0]
    assert preview["brand"] == "Acme AI"
    assert preview["status"] == "READY_FOR_REVIEW_AND_SIGNING"
    assert preview["agency_margin_pct"] == 25.0
    assert preview["creators"][0]["channel_name"] == "AI Tools Review"
    assert calls == []
    assert path.read_bytes() == before
    assert path.stat().st_mtime_ns == mtime
    assert await reader.list_matches() == []
    brand = await reader.get_brand("brand-1")
    creator = await reader.get_creator("creator-1")
    assert brand.qualification_status == "interested"
    assert creator.outreach_status == "rate_confirmed"


@pytest.mark.asyncio
async def test_real_match_creates_handoff_pauses_both_sides_and_notifies(state, monkeypatch):
    from sellbird.agents.matchmaker import Matchmaker

    await state.upsert_brand(_brand())
    await state.upsert_creator(_creator())
    calls = _fake_telegram_module(monkeypatch)

    result = await Matchmaker(
        state, _config(enabled=True), _env(telegram_bot_token="t", telegram_chat_id="c")
    ).run()

    assert result["matches_created"] == 1
    matches = await state.list_matches()
    assert len(matches) == 1
    assert matches[0].status == "READY_FOR_REVIEW_AND_SIGNING"
    assert matches[0].creator_ids == ["creator-1"]
    assert matches[0].agency_margin_pct == 25.0
    assert (await state.get_brand("brand-1")).qualification_status == "matched"
    assert (await state.get_creator("creator-1")).outreach_status == "matched"
    assert matches[0].telegram_notified_at
    assert len(calls) == 1 and calls[0]["match"].id == matches[0].id
    async with state._connect() as db:
        async with db.execute(
            "SELECT action_type, details_json FROM actions WHERE action_type = 'matchmaking_handoff'"
        ) as cur:
            rows = await cur.fetchall()
    assert len(rows) == 1
    assert "match_id" in rows[0][1]


@pytest.mark.asyncio
async def test_a_creator_in_a_live_handoff_is_not_matched_again(state):
    await state.upsert_creator(_creator())
    await state.upsert_creator(
        _creator(
            id="creator-2",
            channel_id="UC-two",
            channel_name="Workflow Channel",
            channel_url="https://youtube.com/channel/UC-two",
            business_email="business@workflow.example",
        )
    )
    await state.create_match(
        DealMatch(brand_id="other-brand", creator_ids=["creator-1"])
    )

    available = await state.get_confirmed_creators_for_matching()

    assert [c.id for c in available] == ["creator-2"]


@pytest.mark.asyncio
async def test_upserts_keep_confirmed_budget_rate_and_status(state):
    await state.upsert_brand(
        _brand(budget_min_usd=3000, budget_max_usd=9000, qualification_status="qualified")
    )
    await state.upsert_creator(
        _creator(integration_rate_usd=2500, outreach_status="rate_confirmed")
    )

    await state.upsert_brand(
        _brand(budget_min_usd=0, budget_max_usd=0, qualification_status="discovered")
    )
    await state.upsert_creator(
        _creator(integration_rate_usd=0, outreach_status="discovered", rate_confirmed=False)
    )

    brand = await state.get_brand("brand-1")
    creator = await state.get_creator("creator-1")
    assert (brand.budget_min_usd, brand.budget_max_usd) == (3000, 9000)
    assert brand.qualification_status == "qualified"
    assert creator.integration_rate_usd == 2500
    assert creator.rate_confirmed is True
    assert creator.outreach_status == "rate_confirmed"


@pytest.mark.asyncio
async def test_brand_discovery_query_rotation_is_config_driven_and_dry_run_safe(state):
    from sellbird.discovery.brands import BrandDiscoverer

    cfg = _config(brand_discovery_queries=["first query", "second query"])
    discoverer = BrandDiscoverer(state, cfg, _env())

    assert await discoverer._next_query(dry_run=True) == "first query"
    assert await discoverer._next_query(dry_run=True) == "first query"
    assert await state.get_setting("brand_discovery_query_idx") in (None, "")

    assert await discoverer._next_query() == "first query"
    assert await state.get_setting("brand_discovery_query_idx") == "1"
    assert await discoverer._next_query() == "second query"


@pytest.mark.asyncio
async def test_creator_discovery_uses_configured_queries_and_does_not_persist_in_dry_run(
    state, monkeypatch
):
    from sellbird.discovery.creators import CreatorDiscoverer

    cfg = _config(creator_discovery_queries=["custom one", "custom two"])
    discoverer = CreatorDiscoverer(state, cfg, _env())
    queries: list[str] = []

    async def fake_search(query, *, limit=10):
        queries.append(query)
        n = len(queries)
        return [{
            "channel_id": f"UC-{n}",
            "channel_name": f"Channel {n}",
            "channel_url": f"https://youtube.com/channel/UC-{n}",
        }]

    async def fake_enrich(channel):
        return {
            **channel,
            "subscribers": 50_000,
            "avg_views": 5_000,
            "business_email": "business@example.example",
            "email_status": "guess",
        }

    monkeypatch.setattr(discoverer, "_search_creators", fake_search)
    monkeypatch.setattr(discoverer, "_enrich_creator", fake_enrich)

    summary = await discoverer.run(limit=2, dry_run=True)

    assert queries == ["custom one", "custom two"]
    assert summary["discovered"] == 2
    assert summary["would_persist"] == 2
    assert summary["saved"] == 0
    assert await state.list_creators() == []


@pytest.mark.asyncio
async def test_dual_outreach_dry_run_counts_candidates_without_writing_or_sending(
    state, monkeypatch
):
    from sellbird.dual_outreach import BrandWriter, CreatorWriter, DualOutreachPipeline

    ran: list[str] = []

    async def fake_candidates(self):
        return [object()]

    async def fake_run(self):
        ran.append(type(self).__name__)

    monkeypatch.setattr(BrandWriter, "_candidate_prospects", fake_candidates)
    monkeypatch.setattr(CreatorWriter, "_candidate_prospects", fake_candidates)
    monkeypatch.setattr(BrandWriter, "run", fake_run)
    monkeypatch.setattr(CreatorWriter, "run", fake_run)

    pipeline = DualOutreachPipeline(state, _config(enabled=True), _env(), brain=Mock())
    summary = await pipeline.run(dry_run=True)

    assert summary["brand"] == 1 and summary["creator"] == 1
    assert summary["dry_run"] is True
    assert ran == []


@pytest.mark.asyncio
async def test_autonomous_tick_is_off_by_default_and_throttles_when_enabled(state, monkeypatch):
    from sellbird import main

    called: list[str] = []

    async def fake_run(self, **kwargs):
        called.append(type(self).__name__)
        return {}

    from sellbird.agents.matchmaker import Matchmaker
    from sellbird.discovery.brands import BrandDiscoverer
    from sellbird.discovery.creators import CreatorDiscoverer
    from sellbird.dual_outreach import DualOutreachPipeline

    for cls in (BrandDiscoverer, CreatorDiscoverer, DualOutreachPipeline, Matchmaker):
        monkeypatch.setattr(cls, "run", fake_run)

    assert await main.autonomous_matchmaking_tick(state, _config(), _env(), Mock()) == {}
    assert called == []

    cfg = _config(enabled=True, autonomous=True, discovery_interval_minutes=60)
    result = await main.autonomous_matchmaking_tick(state, cfg, _env(), Mock())
    assert list(result) == ["brands", "creators", "outreach", "matching"]
    assert len(called) == 4

    called.clear()
    result = await main.autonomous_matchmaking_tick(state, cfg, _env(), Mock())
    assert result == {}
    assert called == []


def test_telegram_handoff_eligibility_is_centralized():
    from sellbird.integrations.telegram import can_notify_match

    deal = DealMatch(status="READY_FOR_REVIEW_AND_SIGNING")
    assert can_notify_match(deal)
    deal.telegram_notified_at = "2026-01-01T00:00:00"
    assert not can_notify_match(deal)
    assert not can_notify_match(DealMatch(status="approved"))
    assert not can_notify_match(DealMatch(status="rejected"))
    assert not can_notify_match(DealMatch(status="paused"))


def test_cli_dry_run_preview_shows_the_handoff_without_an_api_call(
    sync_state, monkeypatch, capsys
):
    from argparse import Namespace

    from sellbird import cli

    asyncio.run(sync_state.create_match(
        DealMatch(brand_name="Acme AI", status="READY_FOR_REVIEW_AND_SIGNING")
    ))
    calls = _fake_telegram_module(monkeypatch)
    # cmd_matchmaking imports these inside the function, from sellbird.config.
    monkeypatch.setattr(sys.modules["sellbird.config"], "load_config", lambda: _config())
    monkeypatch.setattr(sys.modules["sellbird.config"], "load_env", _env)
    monkeypatch.setattr(sys.modules["sellbird.state"], "DB_PATH", sync_state.db_path)

    cli.cmd_matchmaking(Namespace(
        matchmaking_action="notify", match_id="", side="", limit=8, dry_run=True,
    ))

    out = capsys.readouterr().out
    assert "[DRY RUN]" in out and "no API call" in out
    assert "MATCH READY FOR REVIEW" in out
    assert calls == []
    match = asyncio.run(sync_state.list_matches())[0]
    assert match.telegram_notified_at == ""


def test_cli_notify_does_not_resend_an_already_delivered_handoff(
    sync_state, monkeypatch, capsys
):
    from argparse import Namespace

    from sellbird import cli

    asyncio.run(sync_state.create_match(
        DealMatch(
            brand_name="Acme AI",
            status="READY_FOR_REVIEW_AND_SIGNING",
            telegram_notified_at="2026-01-01T00:00:00",
            telegram_message_id="7",
        )
    ))
    calls = _fake_telegram_module(monkeypatch)
    monkeypatch.setattr(sys.modules["sellbird.config"], "load_config", lambda: _config())
    monkeypatch.setattr(sys.modules["sellbird.config"], "load_env", _env)
    monkeypatch.setattr(sys.modules["sellbird.state"], "DB_PATH", sync_state.db_path)

    cli.cmd_matchmaking(Namespace(
        matchmaking_action="notify", match_id="", side="", limit=8, dry_run=False,
    ))

    assert "not awaiting a Telegram handoff" in capsys.readouterr().out
    assert calls == []


def test_cli_dry_run_on_a_fresh_install_never_creates_the_real_database(
    tmp_path, monkeypatch, capsys
):
    from argparse import Namespace

    from sellbird import cli

    missing = tmp_path / "data" / "sellbird.db"
    monkeypatch.setattr(sys.modules["sellbird.state"], "DB_PATH", str(missing))
    monkeypatch.setattr(sys.modules["sellbird.config"], "load_config", lambda: _config())
    monkeypatch.setattr(sys.modules["sellbird.config"], "load_env", _env)

    cli.cmd_matchmaking(Namespace(
        matchmaking_action="status", match_id="", side="", limit=8, dry_run=True,
    ))

    out = capsys.readouterr().out
    assert "DRY RUN" in out and "empty scratch database" in out
    assert not missing.exists()
    assert not (tmp_path / "data").exists()


def test_openai_compat_normalizes_urls_and_validates_setup(monkeypatch):
    from sellbird.integrations import openai_compat as compat

    assert compat._normalize_completions_url("https://api.example/v1") == (
        "https://api.example/v1/chat/completions"
    )
    assert compat._normalize_completions_url("https://api.example/api/v1/") == (
        "https://api.example/api/v1/chat/completions"
    )
    assert compat._normalize_completions_url("https://api.example/v1/chat/completions") == (
        "https://api.example/v1/chat/completions"
    )

    client = compat.OpenAICompatClient(base_url="", model="", api_key="")
    with pytest.raises(compat.OpenAICompatError, match="BASE_URL"):
        compat.asyncio.run(client.preflight())
    client = compat.OpenAICompatClient(base_url="https://api.example/v1", model="", api_key="k")
    with pytest.raises(compat.OpenAICompatError, match="MODEL"):
        compat.asyncio.run(client.preflight())
    client = compat.OpenAICompatClient(base_url="https://api.example/v1", model="m", api_key="")
    with pytest.raises(compat.OpenAICompatError, match="API_KEY"):
        compat.asyncio.run(client.preflight())


class _FakeResponse:
    def __init__(self, status_code, data=None, headers=None, text=""):
        self.status_code = status_code
        self._data = data
        self.headers = headers or {}
        self.text = text

    def json(self):
        if self._data is None:
            raise ValueError("not json")
        return self._data


class _FakeAsyncClient:
    script: list = []
    calls: list[dict] = []
    timeouts: list = []

    def __init__(self, timeout=None):
        self.timeouts.append(timeout)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, *, json, headers):
        self.calls.append({"url": url, "json": json, "headers": headers})
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.mark.asyncio
async def test_openai_compat_retries_rate_limits_and_falls_back(monkeypatch):
    from sellbird.integrations import openai_compat as compat

    sleeps: list[float] = []
    monkeypatch.setattr(compat.asyncio, "sleep", lambda d: sleeps.append(d) or _noop())
    _FakeAsyncClient.script = [
        _FakeResponse(429, headers={"Retry-After": "0.01"}),
        _FakeResponse(200, {
            "model": "primary",
            "choices": [{"message": {"content": "hello"}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
        }),
    ]
    _FakeAsyncClient.calls = []
    monkeypatch.setattr(
        compat.httpx, "AsyncClient",
        lambda **kwargs: _FakeAsyncClient(timeout=kwargs.get("timeout")),
    )

    client = compat.OpenAICompatClient(
        base_url="https://api.example/v1", api_key="k", model="primary",
        min_interval_seconds=0,
    )
    result = await client.run("hi", max_retries=1)

    assert result.text == "hello"
    assert result.usage == {"input_tokens": 3, "output_tokens": 2}
    assert sleeps == [0.01]
    assert len(_FakeAsyncClient.calls) == 2
    assert _FakeAsyncClient.calls[0]["url"] == "https://api.example/v1/chat/completions"
    assert _FakeAsyncClient.calls[0]["json"]["model"] == "primary"

    _FakeAsyncClient.script = [
        _FakeResponse(429, headers={}),
        _FakeResponse(200, {"model": "backup", "choices": [{"message": {"content": "ok"}}]}),
    ]
    _FakeAsyncClient.calls = []
    client = compat.OpenAICompatClient(
        base_url="https://api.example/v1", api_key="k", model="primary",
        fallback_models="backup", min_interval_seconds=0,
    )
    result = await client.run("hi", max_retries=0)

    assert result.text == "ok"
    assert [c["json"]["model"] for c in _FakeAsyncClient.calls] == ["primary", "backup"]


async def _noop():
    return None


@pytest.mark.asyncio
async def test_openai_compat_retries_timeouts_with_explicit_timeout(monkeypatch):
    from sellbird.integrations import openai_compat as compat

    monkeypatch.setattr(compat.asyncio, "sleep", lambda d: _noop())
    _FakeAsyncClient.script = [
        httpx.TimeoutException("slow"),
        _FakeResponse(200, {"choices": [{"message": {"content": "recovered"}}]}),
    ]
    _FakeAsyncClient.calls = []
    _FakeAsyncClient.timeouts = []
    monkeypatch.setattr(
        compat.httpx, "AsyncClient",
        lambda **kwargs: _FakeAsyncClient(timeout=kwargs.get("timeout")),
    )

    client = compat.OpenAICompatClient(
        base_url="https://api.example/v1", api_key="k", model="m",
        timeout=9.0, min_interval_seconds=0,
    )
    result = await client.run("hi", timeout=12.0, max_retries=1)

    assert result.text == "recovered"
    assert len(_FakeAsyncClient.calls) == 2
    assert _FakeAsyncClient.timeouts[0].read == 12.0


@pytest.mark.asyncio
async def test_openai_compat_throttles_between_calls(monkeypatch):
    from sellbird.integrations import openai_compat as compat

    client = compat.OpenAICompatClient(
        base_url="https://api.example/v1", api_key="k", model="m",
        min_interval_seconds=1.0,
    )
    await client._throttle()
    slept: list[float] = []
    monkeypatch.setattr(compat.time, "monotonic", lambda: client._last_call_at + 0.4)
    monkeypatch.setattr(compat.asyncio, "sleep", lambda d: slept.append(d) or _noop())

    await client._throttle()

    assert slept == [pytest.approx(0.6)]


def test_dashboard_stays_loopback_only_unless_hosted_is_opted_in(monkeypatch):
    from sellbird import dashboard

    with pytest.raises(dashboard.DashboardSetupError, match="only listens on this machine"):
        dashboard._check_loopback_bind("0.0.0.0")
    assert dashboard._check_loopback_bind("127.0.0.1") == "127.0.0.1"
    assert dashboard._check_loopback_bind("0.0.0.0", hosted=True) == "0.0.0.0"

    monkeypatch.setenv("PUBLIC_DASHBOARD_HOST", "sellbird.example")
    url = dashboard.dashboard_url("0.0.0.0", port=8080, hosted=True)
    assert url.startswith("https://sellbird.example/#token=")


def test_dashboard_cli_uses_port_env_only_in_hosted_mode(monkeypatch):
    from argparse import Namespace

    from sellbird import cli, dashboard

    seen: dict = {}
    monkeypatch.setenv("PORT", "8123")
    monkeypatch.setattr(dashboard, "start_dashboard", lambda **kwargs: seen.update(kwargs))

    cli.cmd_dashboard(Namespace(host="127.0.0.1", port=5555, hosted=True, url=False))
    assert seen == {"host": "0.0.0.0", "port": 8123, "hosted": True}

    seen.clear()
    cli.cmd_dashboard(Namespace(host="127.0.0.1", port=5555, hosted=False, url=False))
    assert seen == {"host": "127.0.0.1", "port": 5555, "hosted": False}


def test_dashboard_hosted_can_be_opted_in_by_env(monkeypatch):
    from argparse import Namespace

    from sellbird import cli, dashboard

    seen: dict = {}
    monkeypatch.setenv("PORT", "8123")
    monkeypatch.setenv("SELLBIRD_HOSTED", "1")
    monkeypatch.setattr(dashboard, "start_dashboard", lambda **kwargs: seen.update(kwargs))

    cli.cmd_dashboard(Namespace(host="127.0.0.1", port=5555, hosted=False, url=False))
    assert seen == {"host": "0.0.0.0", "port": 8123, "hosted": True}


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"DATA_DIR": "ONE"}, "ONE"),
        ({"DATA_DIR": "ONE", "SELLBIRD_DATA_DIR": "TWO"}, "TWO"),
    ],
)
def test_data_dir_env_overrides_are_honoured(tmp_path, monkeypatch, env, expected):
    from sellbird import paths

    mapping = {k: str(tmp_path / v) for k, v in env.items()}
    assert paths.resolve_data_dir(tmp_path, env=mapping) == (tmp_path / expected).resolve()
    monkeypatch.setattr(paths, "data_dir", lambda root=None: paths.resolve_data_dir(root, env=mapping))
    assert paths.data_dir(tmp_path) == (tmp_path / expected).resolve()


def test_data_dir_env_is_read_before_sellbird_imports(tmp_path):
    code = (
        "from sellbird.paths import DATA_DIR, data_dir; "
        "print(DATA_DIR); print(data_dir())"
    )
    env = os.environ.copy()
    env["DATA_DIR"] = str(tmp_path / "railway-data")
    env.pop("SELLBIRD_DATA_DIR", None)
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(PROJECT_ROOT), env=env, capture_output=True, text=True, timeout=30,
    )

    assert result.returncode == 0, result.stderr
    expected = str((tmp_path / "railway-data").resolve())
    assert result.stdout.splitlines() == [expected, expected]


def test_openai_compat_parses_provider_chain(monkeypatch):
    from sellbird.integrations import openai_compat as compat

    monkeypatch.delenv("OPENAI_COMPAT_PROVIDERS", raising=False)
    chain = json.dumps([
        {"name": "agentrouter", "base_url": "https://agentrouter.org/v1",
         "api_key": "ar-key", "model": "gpt-5.6-sol"},
        {"name": "openrouter", "base_url": "https://openrouter.ai/api/v1",
         "api_key": "or-key", "model": "meta-llama/llama-3.3-70b-instruct:free"},
        {"name": "nvidia", "base_url": "https://integrate.api.nvidia.com/v1/",
         "api_key": "nv-key", "model": "meta/llama-3.3-70b-instruct"},
    ])
    client = compat.OpenAICompatClient(providers=chain)
    assert [(p.name, p.endpoint) for p in client.providers] == [
        ("agentrouter", "https://agentrouter.org/v1/chat/completions"),
        ("openrouter", "https://openrouter.ai/api/v1/chat/completions"),
        ("nvidia", "https://integrate.api.nvidia.com/v1/chat/completions"),
    ]
    assert compat.asyncio.run(client.preflight()) is None
    assert len(client.fingerprint()) == 3

    shorthand = compat.OpenAICompatClient(
        providers=("groq|https://api.groq.com/openai/v1|g-key|llama-3.3-70b-versatile;"
                   "nvidia|https://integrate.api.nvidia.com/v1|n-key|meta/llama-3.3-70b-instruct")
    )
    assert [p.name for p in shorthand.providers] == ["groq", "nvidia"]
    assert shorthand.providers[0].api_key == "g-key"


@pytest.mark.asyncio
async def test_openai_compat_falls_back_to_next_provider_on_auth(monkeypatch):
    from sellbird.integrations import openai_compat as compat

    _FakeAsyncClient.calls = []
    _FakeAsyncClient.script = [
        _FakeResponse(401, text="bad key"),
        _FakeResponse(200, {
            "model": "llama", "choices": [{"message": {"content": "ok"}}],
        }),
    ]
    monkeypatch.setattr(
        compat.httpx, "AsyncClient",
        lambda **kwargs: _FakeAsyncClient(timeout=kwargs.get("timeout")),
    )
    client = compat.OpenAICompatClient(
        providers=json.dumps([
            {"name": "bad", "base_url": "https://one.example/v1", "api_key": "bad-key",
             "model": "m"},
            {"name": "good", "base_url": "https://two.example/v1", "api_key": "good-key",
             "model": "m"},
        ]),
        min_interval_seconds=0,
    )
    result = await client.run("hi", max_retries=0)

    assert result.text == "ok"
    assert result.provider == "good"
    assert [c["url"] for c in _FakeAsyncClient.calls] == [
        "https://one.example/v1/chat/completions",
        "https://two.example/v1/chat/completions",
    ]
    assert [c["headers"]["Authorization"] for c in _FakeAsyncClient.calls] == [
        "Bearer bad-key", "Bearer good-key",
    ]


def test_brain_passes_provider_chain_to_compat_client():
    from sellbird.brain import Brain
    from sellbird.config import BrainConfig

    chain = json.dumps([
        {"name": "agentrouter", "base_url": "https://agentrouter.org/v1",
         "api_key": "ar-key", "model": "gpt-5.6-sol"},
    ])
    brain = Brain(None, BrainConfig(provider="openai_compat"),
                  env=_env(openai_compat_providers=chain))
    assert [p.name for p in brain.openai_compat.providers] == ["agentrouter"]


def test_matchmaking_env_overrides_are_applied(monkeypatch):
    from sellbird.config import load_config

    monkeypatch.setenv("BRAIN_PROVIDER", "openai_compat")
    monkeypatch.setenv("EMAIL_PROVIDER", "smtp")
    monkeypatch.setenv("MATCHMAKING_ENABLED", "true")
    monkeypatch.setenv("MATCHMAKING_AUTONOMOUS", "true")
    monkeypatch.setenv("MATCHMAKING_DISCOVERY_INTERVAL_MINUTES", "5")  # clamped to 15
    monkeypatch.setenv("MATCHMAKING_DISCOVERY_LIMIT", "99")             # clamped to 25
    monkeypatch.setenv("MATCHMAKING_AGENCY_MARGIN_PCT", "30")
    monkeypatch.setenv("MATCHMAKING_MIN_MATCH_SCORE", "70")

    cfg = load_config(str(PROJECT_ROOT / "sellbird.yaml"))
    assert cfg.brain.provider == "openai_compat"
    assert cfg.channels.email.provider == "smtp"
    assert cfg.matchmaking.enabled is True
    assert cfg.matchmaking.autonomous is True
    assert cfg.matchmaking.discovery_interval_minutes == 15
    assert cfg.matchmaking.discovery_limit == 25
    assert cfg.matchmaking.agency_margin_pct == 30
    assert cfg.matchmaking.min_match_score == 70


def test_hosted_setup_uses_persistent_config_and_skips_local_env(tmp_path, monkeypatch):
    from sellbird import config as config_mod
    from sellbird import dashboard, main as main_mod

    data_dir = tmp_path / "railway-data"
    data_dir.mkdir()
    monkeypatch.setenv("SELLBIRD_HOSTED", "1")
    monkeypatch.setattr(config_mod, "DATA_DIR", data_dir)

    # No .env on a container, and the shipped template still has placeholders.
    assert main_mod._needs_setup() is True

    target = dashboard._offer_config_file()
    assert target == data_dir / "sellbird.local.yaml"
    assert target.exists()
    text = target.read_text(encoding="utf-8").replace(
        'company: "YOUR_AGENCY_NAME"', 'company: "Acme Agency"'
    ).replace('name: "Your Product"', 'name: "Creator Matchmaking"')
    target.write_text(text, encoding="utf-8")

    assert Path(config_mod._find_config_file()) == target
    assert main_mod._needs_setup() is False
    # A second save must not overwrite the trained override with the template.
    assert dashboard._offer_config_file() == target
    assert "Acme Agency" in target.read_text(encoding="utf-8")


def test_hosted_autostart_predicate(monkeypatch):
    from sellbird import dashboard

    monkeypatch.setenv("SELLBIRD_HOSTED", "1")
    monkeypatch.delenv("SELLBIRD_AUTOSTART", raising=False)
    monkeypatch.setenv("MATCHMAKING_ENABLED", "true")
    monkeypatch.setenv("MATCHMAKING_AUTONOMOUS", "true")
    assert dashboard._autostart_requested() is True

    monkeypatch.setenv("MATCHMAKING_ENABLED", "false")
    assert dashboard._autostart_requested() is False

    monkeypatch.setenv("SELLBIRD_AUTOSTART", "1")
    assert dashboard._autostart_requested() is True

    monkeypatch.setenv("SELLBIRD_HOSTED", "0")
    assert dashboard._autostart_requested() is False


def test_hosted_dashboard_starts_engine_on_boot(monkeypatch):
    from sellbird import dashboard

    started: list[bool] = []

    async def fake_start():
        started.append(True)
        return {"success": True, "pid": 123}

    monkeypatch.setenv("SELLBIRD_HOSTED", "")
    monkeypatch.setenv("SELLBIRD_AUTOSTART", "1")
    monkeypatch.setattr(dashboard, "_autostart_requested", lambda: True)
    monkeypatch.setattr(dashboard, "start_sellbird", fake_start)
    monkeypatch.setattr(dashboard, "dashboard_url", lambda *a, **k: "https://example/#token=x")
    monkeypatch.setitem(sys.modules, "sellbird.dashboard_instance", SimpleNamespace(
        write=lambda *a, **k: None, remove=lambda *a, **k: None,
    ))
    monkeypatch.setitem(sys.modules, "uvicorn", SimpleNamespace(run=lambda *a, **k: None))

    dashboard.start_dashboard("0.0.0.0", 8080, hosted=True)
    assert started == [True]
