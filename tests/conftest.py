"""Shared test fixtures, plus a network guard.

WHY THE NETWORK GUARD EXISTS
----------------------------
A test in `test_portfolio_controls.py` monkeypatched the portfolio store but
not `fetch_klines`, so `CIOAgent._returns_for` called the real ccxt client.
`services/market_data.fetch_klines` retries with exponential backoff
(`MAX_RETRIES` attempts, sleeping 1s, 2s, 4s), and this environment has no
route to the exchange APIs — so the suite went from 2 seconds to a 7-minute
timeout with no indication of why.

A hang is the worst failure mode for a test suite: it looks like an infra
problem rather than a bug in the test. This fixture converts an accidental
network call into an immediate, named failure.

It is autouse and applies to every test. A test that genuinely needs to reach
the network must ask for the `allow_network` fixture explicitly, which makes
that dependency visible in the test's signature rather than hidden in its call
graph.
"""

import socket
from typing import Any, Dict, List

import pytest


class _BlockedNetwork(RuntimeError):
    pass


# Loopback must stay open. On Windows, asyncio's ProactorEventLoop builds its
# internal self-pipe with `socket.socketpair()`, which falls back to a real
# TCP connection to 127.0.0.1 — so blocking every connect breaks the event
# loop itself and every async test errors during setup rather than running.
# Only non-loopback destinations are of interest here anyway: the bug this
# guards against is a test reaching api.binance.com.
_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost", "0.0.0.0", ""}


def _is_loopback(address) -> bool:
    if isinstance(address, tuple) and address:
        return str(address[0]) in _LOOPBACK_HOSTS
    # AF_UNIX paths and anything unrecognised: treat as local, since the
    # failure mode being prevented is specifically a remote HTTP call.
    return True


def _guarded(original):
    def wrapper(self_or_addr, *args, **kwargs):
        # socket.socket.connect(self, address) vs socket.create_connection(address)
        if isinstance(self_or_addr, socket.socket):
            address = args[0] if args else None
            if not _is_loopback(address):
                raise _BlockedNetwork(
                    f"This test attempted a real network connection to {address}. Tests must "
                    f"stub their data sources — see tests/conftest.py. A real call retries with "
                    f"exponential backoff against an unreachable host, which hangs the suite "
                    f"instead of failing it. If a network call is genuinely intended, request "
                    f"the `allow_network` fixture."
                )
            return original(self_or_addr, *args, **kwargs)
        if not _is_loopback(self_or_addr):
            raise _BlockedNetwork(
                f"This test attempted a real network connection to {self_or_addr}. "
                f"See tests/conftest.py."
            )
        return original(self_or_addr, *args, **kwargs)

    return wrapper


@pytest.fixture(autouse=True)
def block_network(request, monkeypatch):
    """Fail fast on a real (non-loopback) network call.

    Covers two layers, because the socket layer alone is not enough:

    1. `socket.socket.connect` / `connect_ex` / `create_connection` — catches
       synchronous and ccxt-style calls.
    2. `httpx.AsyncClient.request` — async httpx on Windows goes through the
       proactor event loop's overlapped IO rather than `socket.connect`, so the
       socket patches never see it. A test asserting that a macro fetch
       degrades gracefully silently made a REAL request to api.alternative.me
       and got a live Fear & Greed value back, which is how this gap was found.
    """
    if "allow_network" in request.fixturenames:
        return
    monkeypatch.setattr(socket.socket, "connect", _guarded(socket.socket.connect))
    monkeypatch.setattr(socket.socket, "connect_ex", _guarded(socket.socket.connect_ex))
    monkeypatch.setattr(socket, "create_connection", _guarded(socket.create_connection))

    try:
        import httpx
    except ImportError:  # pragma: no cover - httpx is a declared dependency
        return

    original_request = httpx.AsyncClient.request

    async def _blocked_request(self, method, url, *args, **kwargs):
        # LOOPBACK IS ALLOWED HERE, matching the socket layer above.
        #
        # This guard used to block EVERY httpx request, including 127.0.0.1,
        # while the socket layer three functions up deliberately allowed
        # loopback. That inconsistency meant a test could not stand up a local
        # fake server and exercise real HTTP against it — the only way to test
        # an HTTP adapter's status handling, JSON parsing and timeout behaviour
        # without mocking the very layer under test.
        #
        # The bug this fixture exists to prevent is unchanged and still caught:
        # a test reaching api.binance.com. A test reaching a server it started
        # itself on loopback is not that bug.
        if str(url).split("//")[-1].split("/")[0].split(":")[0] in _LOOPBACK_HOSTS:
            return await original_request(self, method, url, *args, **kwargs)

        raise _BlockedNetwork(
            f"This test attempted a real HTTP request: {method} {url}. Stub the client or the "
            f"function under test — see tests/conftest.py. Request `allow_network` if a live "
            f"call is genuinely intended."
        )

    monkeypatch.setattr(httpx.AsyncClient, "request", _blocked_request)


@pytest.fixture
def allow_network():
    """Opt out of the network block. Presence in a signature is the point."""
    return True


# ---------------------------------------------------------------------------
# Candle helpers
# ---------------------------------------------------------------------------

def make_candles(
    n: int = 120,
    base: float = 100.0,
    drift: float = 0.1,
    spread: float = 2.0,
    volume: float = 1000.0,
) -> List[Dict[str, Any]]:
    """Synthetic OHLCV with a genuine high/low range so ATR is non-zero.

    `drift` per candle gives a deterministic trend; a flat series would make
    every correlation and ATR calculation degenerate, which is a different test
    case (and one the code deliberately reports as unmeasurable).
    """
    out = []
    for i in range(n):
        close = base + i * drift
        out.append(
            {
                "openTime": i * 900_000,
                "open": close - drift,
                "high": close + spread,
                "low": close - spread,
                "close": close,
                "volume": volume,
            }
        )
    return out


def make_correlated_candles(n: int = 120, base: float = 50.0, sign: float = 1.0) -> List[Dict[str, Any]]:
    """A series whose returns correlate +1 (sign=1) or -1 (sign=-1) with
    `make_candles()`'s returns, for exercising the correlation threshold."""
    out = []
    for i in range(n):
        close = base + sign * i * 0.05
        out.append(
            {
                "openTime": i * 900_000,
                "open": close - sign * 0.05,
                "high": close + 1.0,
                "low": close - 1.0,
                "close": close,
                "volume": 500.0,
            }
        )
    return out


@pytest.fixture
def candles():
    return make_candles()


# ---------------------------------------------------------------------------
# The test suite must not read the operator's real LLM configuration
# ---------------------------------------------------------------------------
#
# THE FAILURE THIS PREVENTS, WHICH ACTUALLY HAPPENED
# --------------------------------------------------
# `backend/llm/provider.get_provider()` reads `LLM_PROVIDER` / `LLM_API_KEY` /
# `LLM_MODEL` from the process environment, and `.env` is loaded at import. While
# this project had no model configured, every test that called `reset_provider()`
# and expected `NullProvider` passed for the wrong reason: there was nothing to
# configure, not because the test had isolated anything.
#
# The moment a real NVIDIA key went into `.env`, two tests started building a live
# provider and issuing real HTTP requests to integrate.api.nvidia.com:
#
#     tests/test_graph_contracts.py::test_no_provider_is_configured_by_default
#     tests/test_opportunity_graph.py::test_an_unconfigured_provider_degrades_...
#
# The network guard above caught them, which is the only reason this surfaced as
# a failure rather than as a test suite that quietly bills an API and passes or
# fails depending on whose machine it runs on.
#
# `test_llm_provider.py` already had exactly this fixture locally. Its being
# local was the bug: provider configuration is global state, so the isolation has
# to be global too. That file keeps its own copy — it is harmless, and the
# reasoning belongs next to the tests that deliberately set these variables.
#
# A test that WANTS a configured provider still gets one: `monkeypatch.setenv`
# inside the test runs after this fixture, and `set_provider()` bypasses the
# environment entirely.
# ---------------------------------------------------------------------------
# The tradeable universe must not leak into unrelated tests
# ---------------------------------------------------------------------------
#
# `tradeable_universe` defaults to blocking BTC/USDT, which is the operator's
# preference and not a property of the risk gateway. Most fixtures in this suite
# use BTC/USDT as a generic symbol, so without this every one of them would start
# asserting against an instrument refusal instead of the thing it was written to
# test — and worse, would start PASSING again if the operator later changed their
# mind about BTC.
#
# Empty means "block nothing", which `blocked_symbols` honours as distinct from
# the variable being absent. Tests that are ABOUT the universe set it themselves.
@pytest.fixture(autouse=True)
def isolate_tradeable_universe(monkeypatch):
    monkeypatch.setenv("UNTRADEABLE_SYMBOLS", "")


# THE SUITE MUST NOT READ THE OPERATOR'S REAL WRITE CREDENTIALS EITHER.
#
# Exactly the lesson `isolate_llm_configuration` below already records, hit a
# second time by a different variable. Three tests in `test_api_surface.py`
# POST to `/api/knowledge/relationship` with no credential and asserted 200.
# They passed for YEARS -- not because they had isolated anything, but because
# `TRADES_API_KEY` happened to be unset in `.env`. The moment a real key was
# written there to fix a production outage, all three returned 401 and the
# failure read as an auth regression rather than as a fixture that had never
# controlled its own inputs.
#
# `DASHBOARD_PASSWORD` is cleared for the same reason: it is the other half of
# the same configuration, and a test reading the operator's real one would be
# just as accidental.
#
# WHY WRITES ARE THEN OPENED RATHER THAN AUTHENTICATED. With the key simply
# cleared, `require_write_auth` fails CLOSED and every write test gets a 503 --
# correct behaviour, and not what those tests are about. Making each of them
# carry a bearer header would make every behavioural test partly a test of
# auth, and the refusal would then be the thing most likely to break them.
#
# So the suite pins a KNOWN configuration explicitly instead of inheriting
# whatever `.env` holds. This is the same arrangement as
# `isolate_tradeable_universe` above, and it is set rather than assumed
# precisely because a test that reads its own enablement from a default is
# really a test of the default.
#
# `tests/test_api_auth.py` is the file that OWNS this behaviour and sets both
# variables itself, in the test body or in a fixture, so it still exercises the
# real refusal in both directions. A test body's `monkeypatch` runs after this
# fixture, so it always wins.
# THE SUITE MUST PIN A COHERENT RISK CONFIGURATION, NOT INHERIT ONE.
#
# `start_session` now refuses a configuration whose own drawdown killswitch
# fires before `MIN_LOSSES_BEFORE_HALT` consecutive stop-outs
# (`services/risk_coherence`). The SHIPPED DEFAULTS do not clear that bar --
# MAX_PORTFOLIO_VAR_FRACTION 0.05 against MAX_DRAWDOWN_FROM_HWM 0.10 halts
# after 2.0 losses -- which is precisely the finding that check exists to
# surface, and it is why the check is not a one-line correction to one
# operator's `.env`.
#
# The consequence for the suite is that eleven tests about COMPLETELY
# DIFFERENT refusals (an untradeable symbol, a target below equity, a leverage
# above the ceiling) started failing: `start_session` refused on risk coherence
# before ever reaching the condition each test was written to check. They were
# not wrong; they simply never pinned a risk configuration, so they inherited
# whichever one happened to be in force.
#
# Same shape, and same remedy, as `isolate_write_auth` below and
# `isolate_llm_configuration` further down: pin a KNOWN configuration so a test
# exercises the thing it names. 0.03 against 0.30 survives ten losses, which
# clears the bar with room, so no test is accidentally measuring this check.
#
# `tests/test_risk_coherence.py` is the file that OWNS this behaviour and sets
# both variables itself in each test body, which runs after this fixture and
# therefore wins.
@pytest.fixture(autouse=True)
def isolate_risk_coherence(monkeypatch):
    monkeypatch.setenv("MAX_PORTFOLIO_VAR_FRACTION", "0.03")
    monkeypatch.setenv("MAX_DRAWDOWN_FROM_HWM", "0.30")
    # AND THE REQUIREMENT ITSELF, which this did not pin — so the operator's
    # own `MIN_LOSSES_BEFORE_HALT` leaked in and four tests about a REFUSAL
    # started passing, because the configuration they build to be refused was
    # acceptable under the operator's lower bar.
    #
    # The same isolation lesson as `isolate_write_auth` and
    # `isolate_llm_configuration`, for the third time in this file: a fixture
    # that pins two of three inputs is pinning the operator's third.
    monkeypatch.setenv("MIN_LOSSES_BEFORE_HALT", "8")


@pytest.fixture(autouse=True)
def isolate_write_auth(monkeypatch):
    monkeypatch.delenv("TRADES_API_KEY", raising=False)
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)
    monkeypatch.setenv("ALLOW_UNAUTHENTICATED_WRITES", "true")


@pytest.fixture(autouse=True)
def isolate_loss_brakes(monkeypatch):
    """The suite runs WITH the loss brakes, whatever the operator chose.

    The fourth time this lesson was learned the same way: writing the operator's
    `RUN_UNTIL_TARGET=true` into `.env` turned nine tests of the daily-loss
    limit, the drawdown killswitch and the re-entry cooldown red at once,
    because they inherited the operator's switch and saw every brake off.
    `tests/test_run_until_target.py` sets it explicitly where it is the subject.
    """
    monkeypatch.delenv("RUN_UNTIL_TARGET", raising=False)
    # Operator trading-logic switches (2026-11-13): the suite tests the code's
    # defaults, never whatever the operator's `.env` happens to select.
    for _name in ("DISABLED_ENTRY_STRATEGIES", "GRAPH_BREAKEVEN_AT_R",
                  "REQUIRE_EMA_TREND_ALIGNMENT",
                  # 2026-12-10 switches: the suite tests the code's defaults.
                  "REQUIRE_DAILY_TREND_FOR_LONGS", "LET_WINNERS_RUN",
                  "WINNER_TRAIL_R", "WINNER_MAX_HOLD_MIN", "TAKE_PROFIT_ORDER_TYPE",
                  "TAKE_PROFIT_LIMIT_GRACE_S", "VENUE_CHECK_INTERVAL_S",
                  "TAKE_PROFIT_ORDER_TYPE_REAL",
                  "PROFIT_LOCK_ENABLED", "PROFIT_LOCK_START_PCT", "PROFIT_LOCK_KEEP_PCT",
                  "DECISIONS_MIN_KEEP"):
        monkeypatch.delenv(_name, raising=False)


@pytest.fixture(autouse=True)
def isolate_news_search(monkeypatch):
    """The suite must not read the operator's freenewsapi / tinyfish keys.

    THE SAME LESSON AS `isolate_llm_configuration`, AND IT WAS LEARNED THE SAME
    WAY. `fetch_headlines` gained freenewsapi.io as a fifth source, and
    `validate_market_data` — the single fetch point — calls it, so the call ran
    inside every graph test. With the operator's real key in `.env` the test
    environment started making an authenticated outbound request, and the suite
    HUNG at 78%.

    The network guard did not stop it: it patches `socket.connect`, and a DNS
    lookup happens BEFORE any connect. The symptom was "the suite got slow",
    which is the worst possible presentation of "the tests are talking to the
    internet".

    Cleared rather than faked, so a test that wants this source supplies its
    own key and its own transport. A test that reads its own enablement from
    the operator's `.env` is a test of the operator's `.env`.
    """
    for var in ("freenewsapi", "FREENEWSAPI", "FREE_NEWS_API_KEY",
                "tinyfish", "TINYFISH", "TINYFISH_API_KEY"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def isolate_llm_configuration(monkeypatch):
    from backend.llm.provider import reset_provider

    for var in (
        "LLM_PROVIDER", "LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL",
        "LLM_MODEL_MECHANICAL", "LLM_MODEL_NARRATIVE", "LLM_MODEL_REASONING",
        "OPENAI_API_KEY",
        # The consultation panel reads its own variables and would otherwise let
        # a configured second opinion reach the network from a test too.
        "LLM_CONSULT_PANEL",
    ):
        monkeypatch.delenv(var, raising=False)

    # Reset BOTH SIDES of the singleton. Clearing the environment does nothing if
    # an earlier test already cached a live provider — which is precisely how
    # `test_no_provider_is_configured_by_default` passed alone and failed in a
    # full run.
    reset_provider()
    yield
    reset_provider()


# ---------------------------------------------------------------------------
# The test suite must not reach the operator's real database, or inherit
# another test's agent singletons
# ---------------------------------------------------------------------------
#
# WHY BOTH OF THESE BECAME NECESSARY AT THE SAME MOMENT
# ------------------------------------------------------
# For most of this project's life `DATABASE_URL` was wrong, so `init_db()` failed
# and `get_db_pool()` returned None everywhere. `test_position_persistence.py`
# says so in its own docstring: "There is no Postgres in this suite". Every test
# that touches storage passes a fake pool, and the ones that do not were relying
# on a real connection being IMPOSSIBLE rather than on being isolated.
#
# That stopped being true the moment the working credentials were restored. A
# single test that starts the app (a TestClient triggers the lifespan, which
# calls `init_db`) would now connect to the operator's live trading database and
# apply the schema to it. That is the same class of accident as the LLM guard
# above, where two tests began issuing real HTTP requests the day a real key
# landed in `.env` — and the consequences here are worse than a billed token.
#
# Pointing DATABASE_URL at an unroutable address makes the failure mode the one
# every storage path is already written and tested against: no pool, and a
# stated reason.
#
# The singleton reset is the second half. `get_position_monitor` and
# `get_execution_agent` used to construct a NEW agent per call — which was a bug,
# and is now fixed — but the fix means one test's open positions would otherwise
# be the next test's starting book.
@pytest.fixture(autouse=True)
def isolate_backend_state(monkeypatch):
    # 192.0.2.0/24 is TEST-NET-1 (RFC 5737): reserved for documentation and
    # guaranteed not to route. Chosen over localhost-with-a-bad-port so a
    # developer running Postgres on a non-default port cannot be reached either.
    monkeypatch.setenv(
        "DATABASE_URL", "postgresql://tests:tests@192.0.2.1:5432/does-not-exist"
    )

    from backend.agents.execution_agent import reset_execution_agent
    from backend.agents.position_monitor import reset_position_monitor

    from backend.services.reentry_cooldown import reset as reset_reentry_cooldown

    # Module state: one test's losing close must not refuse the next test's entry.
    reset_position_monitor()
    reset_execution_agent()
    reset_reentry_cooldown()
    yield
    reset_position_monitor()
    reset_execution_agent()
    reset_reentry_cooldown()


# ---------------------------------------------------------------------------
# The test suite must not reach the operator's real database or agent singletons
# ---------------------------------------------------------------------------
#
# WHY THIS APPEARED ONLY NOW
# --------------------------
# Until the working DATABASE_URL was recovered, `init_db()` always failed and
# `get_db_pool()` returned None for every test — so "there is no Postgres in this
# suite" (tests/test_position_persistence.py says exactly that) was true by
# accident rather than by design. The moment the credentials were fixed, any test
# that drives the FastAPI app through its lifespan would connect to the
# operator's live trading database and write to it.
#
# That is the same shape as the LLM-config leak above: a suite that passed for
# the wrong reason, one config change away from doing real damage. Tests that
# genuinely want a pool already inject a fake one with `monkeypatch.setattr(...,
# get_db_pool, ...)`, which is unaffected by this.
#
# The URL is pointed at a port nothing listens on rather than deleted, because
# `settings.DATABASE_URL` has a non-empty default and code paths that build a DSN
# string should still get a well-formed one.
@pytest.fixture(autouse=True)
def isolate_database(monkeypatch):
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://test:test@127.0.0.1:1/tradingos_test_never_reachable",
    )
    yield


# The agent accessors are process-wide singletons (`get_position_monitor`,
# `get_execution_agent`). Without this, one test's open positions become the next
# test's starting book — and the failure would show up as an unrelated assertion
# about a position nobody opened.
@pytest.fixture(autouse=True)
def isolate_agent_singletons():
    from backend.agents.execution_agent import reset_execution_agent
    from backend.agents.position_monitor import reset_position_monitor

    def _clear_process_caches():
        # PER-PROCESS THROTTLES MAKE TESTS ORDER-DEPENDENT, and one did
        # immediately. `supervisor_agent` records its scope refusal at most
        # once per symbol per hour (F10 — 27 identical rows a minute were
        # evicting every real decision), so a second test on the same symbol
        # saw NO refusal recorded and failed, while passing when run alone.
        # Cleared here for the same reason the singletons above are.
        # SESSIONS LEAKED BETWEEN TESTS, and that was the "three unknown
        # failures" at ~76% of the suite. `trading_session._sessions` is a
        # module dict; a test that started a session left it ACTIVE, so every
        # later `risk_gateway.gate()` call saw `active_session_leverage()` as
        # non-None and switched to BROKER sizing. Three `test_risk_gateway`
        # tests that assert the no-session RISK path (Kelly / fixed-fractional
        # notes, 1x leverage) then failed in the full run and passed alone.
        try:
            import backend.services.trading_session as _ts

            _ts._real_balance_cache.update({"value": None, "at": 0.0, "error": None})
        except Exception:  # noqa: BLE001
            pass
        for module_path, attr in (
            ("backend.agents.supervisor_agent", "_scope_refusal_logged"),
            ("backend.services.trading_session", "_throttled_notes"),
            ("backend.services.trading_session", "_sessions"),
            ("backend.services.trading_session", "_tasks"),
            # The graph-refusal throttle (I-5): one test's recorded verdict must
            # not suppress the next test's identical one.
            ("backend.services.execution_service", "_graph_refusal_last"),
        ):
            try:
                import importlib

                getattr(importlib.import_module(module_path), attr).clear()
            except Exception:  # noqa: BLE001 - isolation must never fail a test
                pass

    reset_position_monitor()
    reset_execution_agent()
    _clear_process_caches()
    yield
    reset_position_monitor()
    reset_execution_agent()
    _clear_process_caches()


@pytest.fixture(autouse=True)
def isolate_ai_memory_file(monkeypatch, tmp_path):
    """No test may write the REAL `backend/data/ai_memory.json` (2026-12-11).

    That file is the live learning ledger: it feeds the daily-loss check, the
    win rate and the Kelly input. Two tests reached it through the real
    reflection path — `test_reset_paper::test_the_reset_clears_memory_not_just_storage`
    and `test_review_critical::test_a_closed_position_does_not_raise_in_the_reflection_handler`
    — so running the suite on the server would book a fake -2.50 SOL loss into
    the account's own history. It already had on this checkout: the (gitignored)
    file held exactly that row, dated 2026-11-04. Found by checking the file's
    hash after every test.

    Each test gets a private copy of the file's current contents, so a test that
    reads the shipped default still sees one. Tests that point MEMORY_FILE
    somewhere themselves still win: their monkeypatch runs after this one.
    """
    import shutil

    from backend.services import ai_memory as _mem

    # Its own sub-folder: tests that set up their own memory file use
    # `tmp_path / "ai_memory.json"`, and sharing that path would hand them this
    # pre-filled copy instead of the empty file they expect.
    private_dir = tmp_path / "_isolated_ai_memory"
    private_dir.mkdir(exist_ok=True)
    private = private_dir / "ai_memory.json"
    try:
        shutil.copyfile(_mem.MEMORY_FILE, private)
    except OSError:
        pass  # absent is a legitimate starting state; the module creates it
    monkeypatch.setattr(_mem, "MEMORY_FILE", str(private))
