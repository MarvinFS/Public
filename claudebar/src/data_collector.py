"""Coordinate data collection from all sources."""

from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import logging

from models import (UsageSnapshot, OpenAISnapshot, DeepSeekSnapshot, AntigravitySnapshot,
                    CombinedSnapshot, Engine, ModelUsage, DAILY_HISTORY_DAYS,
                    SESSION_WINDOW_HOURS, WEEKLY_WINDOW_HOURS)
from log_parser import collect_entries, aggregate_usage, daily_costs
from oauth_usage import fetch_oauth_usage, OAuthUsageData
from openai_usage import fetch_openai_usage
from antigravity_usage import fetch_antigravity_usage, get_antigravity_local_usage
from codex_log_parser import CodexTokenUsage, get_codex_daily_usage, get_codex_usage_and_models
from config import Config, get_claude_projects_dir
import model_catalog
import deepseek_auth
import claude_cli_snapshot
import quota_history
from deepseek_usage import fetch_usage, fetch_summary, last_n_days, month_days, previous_month_days
from currency import ExchangeRates, get_exchange_rates, to_usd
from forecast import as_utc
from snapshot_cache import save_cache, load_cache, load_deepseek_cache, load_antigravity_cache

logger = logging.getLogger("claudebar")

#: While the OAuth fetch stays broken, repeat the warning no more often than
#: this. A five-minute refresh would otherwise write 288 identical lines a day.
OAUTH_REMINDER_INTERVAL = timedelta(hours=1)


def _record_quota(key: str, percent_used: float, resets_at: Optional[datetime], at: datetime) -> None:
    """Add one reading of a quota window to the history, as the percent still left.

    Only a branch that parsed a live response may call this, never a cache fallback:
    a replayed figure would be charted as if it were taken now."""
    quota_history.append(key, min(max(100.0 - percent_used, 0.0), 100.0), resets_at, at)


# The figures a failed live reading takes from the cache, per engine. Extra usage and
# banked resets are cached values too: a reset is never offered from a cached reading.
_CLAUDE_CACHED = ("session_percent", "session_reset", "session_resets_at",
                  "weekly_percent", "weekly_reset", "weekly_resets_at",
                  "extra_enabled", "extra_percent", "extra_used", "extra_limit", "extra_currency",
                  "banked", "extra_buckets")
_CODEX_CACHED = ("session_percent", "session_reset", "session_available", "session_resets_at",
                 "weekly_percent", "weekly_reset", "weekly_resets_at",
                 "session_window_hours", "weekly_window_hours", "banked",
                 "credits_remaining", "plan_type")
_ANTIGRAVITY_CACHED = ("session_percent", "session_reset", "session_available", "session_resets_at",
                       "weekly_percent", "weekly_reset", "weekly_resets_at",
                       "session_window_hours", "weekly_window_hours",
                       "extra_buckets", "plan_type", "email")
# DeepSeek's two halves fail independently, so each has its own list.
_DEEPSEEK_BALANCE_CACHED = ("balance_available", "balance_usable", "balance_total",
                            "balance_topped_up", "balance_granted", "balance_currency",
                            "balance_fetched_at")
_DEEPSEEK_USAGE_CACHED = ("usage_available", "usage_currency", "today_cost_usd",
                          "today_tokens", "month_cost_usd", "month_tokens",
                          "last7_cost_usd", "last7_tokens", "daily_costs",
                          "prev_month_cost_usd", "prev_month_tokens",
                          "total_cost_usd", "total_cost_available",
                          "daily_tokens", "daily_requests", "daily_dates",
                          "models_used", "usage_fetched_at")


def _carry_cached(snapshot, cached, names: tuple) -> None:
    """Copy the named figures of the cached snapshot over the live one."""
    for name in names:
        setattr(snapshot, name, getattr(cached, name))


def _fall_back_to_cache(snapshot, cached, names: tuple) -> None:
    """Show the cached figures for a reading that failed, marked stale as of that
    engine's own last reading: `stale_since` is the cached snapshot's, never the third
    value of load_cache(), which is the later of the two engines' times."""
    _carry_cached(snapshot, cached, names)
    snapshot.is_stale = True
    snapshot.stale_since = cached.stale_since


class _LazyRates:
    """One refresh's exchange rates, looked up the first time a conversion reads `.rates` and
    kept for the rest of the refresh. `to_usd` never reads them for an amount in USD, so an
    account that reports USD touches neither the rates file nor the network."""

    def __init__(self) -> None:
        self._table: Optional[ExchangeRates] = None

    @property
    def rates(self) -> dict:
        if self._table is None:
            self._table = get_exchange_rates()
        return self._table.rates


def _window_hours(window, default: float) -> float:
    """A window's length in hours as the API reported it, else the default."""
    seconds = getattr(window, "window_seconds", 0) if window else 0
    return seconds / 3600 if seconds > 0 else default


def format_duration(since: Optional[datetime]) -> str:
    """Elapsed time as a short human string for a log line."""
    if since is None:
        return "unknown"
    seconds = int((datetime.now() - since).total_seconds())
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes}m"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h"


class DataCollector:
    """Collects and aggregates usage data from all sources."""

    def __init__(self, projects_dir: Optional[Path] = None,
                 on_oauth_failure: Optional[callable] = None,
                 on_oauth_success: Optional[callable] = None,
                 config: Optional[Config] = None):
        self.projects_dir = projects_dir or get_claude_projects_dir()
        # The engine switches are read from here at every refresh, never copied: the Settings
        # dialog changes this one object in place. None means every engine is on.
        self._config = config
        self._active_engine: Engine = Engine.CLAUDE
        self._on_oauth_failure = on_oauth_failure
        self._on_oauth_success = on_oauth_success
        self._pricing_source = "bundled"

        # Bookkeeping for edge-triggered OAuth logging: the last outcome (None
        # until the first attempt), the failure run, and when it was last
        # mentioned. Success repeats every refresh, so only changes get a line.
        self._oauth_ok: Optional[bool] = None
        self._oauth_failures = 0
        self._oauth_failed_since: Optional[datetime] = None
        self._oauth_last_reminder: Optional[datetime] = None
        self._cli_snapshot_noted = False
        self._antigravity_error: Optional[str] = None

    def set_oauth_callbacks(self, on_failure: Optional[callable] = None,
                            on_success: Optional[callable] = None) -> None:
        """Set OAuth callbacks after initialization."""
        self._on_oauth_failure = on_failure
        self._on_oauth_success = on_success

    def collect(self) -> UsageSnapshot:
        """Collect fresh usage data from all sources."""
        snapshot = UsageSnapshot(timestamp=datetime.now())
        errors = []
        oauth_failed = False

        # Fetch usage limits via OAuth API; on failure fall back to cached data below.
        oauth_data = self._fetch_usage_limits(errors)
        if oauth_data.is_valid:
            if oauth_data.session:
                snapshot.session_percent = oauth_data.session.percent
                snapshot.session_reset = oauth_data.session.reset_str
                snapshot.session_resets_at = oauth_data.session.resets_at
                # A live reading of the session the quota view charts; a response
                # without one must not be recorded as a full quota.
                _record_quota(quota_history.window_key("claude", True), snapshot.session_percent,
                              snapshot.session_resets_at, snapshot.timestamp)
            if oauth_data.weekly:
                snapshot.weekly_percent = oauth_data.weekly.percent
                snapshot.weekly_reset = oauth_data.weekly.reset_str
                snapshot.weekly_resets_at = oauth_data.weekly.resets_at
            if oauth_data.extra:
                snapshot.extra_enabled = oauth_data.extra.enabled
                snapshot.extra_percent = oauth_data.extra.percent
                snapshot.extra_used = oauth_data.extra.used_credits
                snapshot.extra_limit = oauth_data.extra.monthly_limit
                snapshot.extra_currency = oauth_data.extra.currency
            snapshot.banked = oauth_data.banked
            snapshot.extra_buckets = oauth_data.extra_buckets
            snapshot.cli_available = True
        else:
            snapshot.cli_available = False
            oauth_failed = True

        # If OAuth failed, try to load cached OAuth data and notify callback
        if oauth_failed:
            # Notify callback about OAuth failure
            error_msg = errors[-1] if errors else "OAuth authentication failed"
            if self._on_oauth_failure:
                self._on_oauth_failure(error_msg)

            cached_claude, _, _ = load_cache()
            if cached_claude:
                # Use cached OAuth data (session/weekly/extra percentages), marked stale
                _fall_back_to_cache(snapshot, cached_claude, _CLAUDE_CACHED)
            else:
                # No cache and OAuth unavailable - surface it rather than render
                # a silent all-zeros usage panel (the line-121 guard would suppress it).
                snapshot.error_message = error_msg
            if self._apply_cli_snapshot(snapshot):
                errors = [e for e in errors if not e.startswith("OAuth:")]  # superseded by the reading
        else:
            # OAuth succeeded, notify callback to clear any previous error
            if self._on_oauth_success:
                self._on_oauth_success()

        # Collect log data for tokens and models: one parse, several windows.
        try:
            today = snapshot.timestamp.date()
            entries = collect_entries(self.projects_dir)
            _, snapshot.today_tokens, snapshot.today_cost_usd = aggregate_usage(
                entries=entries, start_date=today, end_date=today)
            month_models, snapshot.month_tokens, snapshot.month_cost_usd = aggregate_usage(
                entries=entries, start_date=today.replace(day=1), end_date=today)
            snapshot.models_used = list(month_models.values())
            _, last31_tokens, snapshot.last31_cost_usd = aggregate_usage(
                entries=entries, start_date=today - timedelta(days=DAILY_HISTORY_DAYS - 1), end_date=today)
            snapshot.last31_tokens = last31_tokens.total_tokens
            snapshot.daily_costs = daily_costs(entries, DAILY_HISTORY_DAYS, today)
            snapshot.pricing_source = self._pricing_source
            snapshot.logs_available = True
        except Exception as e:
            snapshot.logs_available = False
            errors.append(f"Logs: {str(e)}")

        if errors and not snapshot.cli_available and not snapshot.logs_available:
            snapshot.error_message = "; ".join(errors)

        # Save to cache on successful OAuth fetch
        if not oauth_failed:
            save_cache(claude=snapshot)

        return snapshot

    def _apply_cli_snapshot(self, snapshot: UsageSnapshot) -> bool:
        """Lay the Claude CLI's saved reading over the cached figures when it is newer.

        The reading comes from a file, so it costs no request and cannot be refused. It
        stays "cached": it is stamped with the time the CLI took it, and banked resets and
        extra usage keep their cached values, so a reset is never offered from it.
        Returns whether it did. Never raises: this is an enhancement behind the endpoint
        call, not a path of its own.
        """
        try:
            reading = claude_cli_snapshot.read()
            if reading is None:
                return False
            if snapshot.stale_since is not None and as_utc(snapshot.stale_since) >= reading.t:
                return False
            usage = reading.usage
            if usage.session:
                snapshot.session_percent = usage.session.percent
                snapshot.session_reset = usage.session.reset_str
                snapshot.session_resets_at = usage.session.resets_at
                self._chart_cli_reading(reading)
            if usage.weekly:
                snapshot.weekly_percent = usage.weekly.percent
                snapshot.weekly_reset = usage.weekly.reset_str
                snapshot.weekly_resets_at = usage.weekly.resets_at
            snapshot.extra_buckets = usage.extra_buckets
            snapshot.is_stale = True
            snapshot.stale_since = reading.t.astimezone().replace(tzinfo=None)
            snapshot.error_message = None
            if not self._cli_snapshot_noted:
                self._cli_snapshot_noted = True
                logger.info("Using the Claude CLI's saved usage reading from %s",
                            f"{snapshot.stale_since:%H:%M}")
            return True
        except Exception as e:
            logger.debug("Claude CLI usage snapshot not used: %s", type(e).__name__)
            return False

    @staticmethod
    def _chart_cli_reading(reading) -> None:
        """Record the session once, at the time the CLI took it; every refused refresh
        reads the same file until the CLI writes a newer one."""
        key = quota_history.window_key("claude", True)
        if any(r.t == reading.t for r in quota_history.load(key, reading.t)):
            return
        session = reading.usage.session
        _record_quota(key, session.percent, session.resets_at, reading.t)

    def _fetch_usage_limits(self, errors: list) -> OAuthUsageData:
        """Fetch usage limits from the OAuth API (caller falls back to cache)."""
        try:
            data = fetch_oauth_usage()
            if data.is_valid:
                self._note_oauth_success()
                return data
            self._note_oauth_failure(data.error or "unknown error")
            errors.append(f"OAuth: {data.error}")
        except Exception as e:
            self._note_oauth_failure(str(e))
            errors.append(f"OAuth: {e}")

        return OAuthUsageData(error=errors[-1] if errors else "OAuth usage unavailable")

    def _note_oauth_success(self) -> None:
        """Log the end of a failure run, then say nothing until it breaks again."""
        if self._oauth_ok is False:
            logger.info("OAuth usage recovered after %d failed attempt(s) over %s",
                        self._oauth_failures, format_duration(self._oauth_failed_since))
        else:
            logger.debug("Usage from OAuth API")
        self._oauth_ok = True
        self._oauth_failures = 0
        self._oauth_failed_since = None
        self._oauth_last_reminder = None
        self._cli_snapshot_noted = False

    def _note_oauth_failure(self, reason: str) -> None:
        """Warn when the fetch breaks, then at most hourly while it stays broken."""
        now = datetime.now()
        if self._oauth_ok is not False:
            self._oauth_ok = False
            self._oauth_failures = 1
            self._oauth_failed_since = now
            self._oauth_last_reminder = now
            logger.warning("OAuth usage unavailable, showing cached data: %s", reason)
            return

        self._oauth_failures += 1
        if now - self._oauth_last_reminder >= OAUTH_REMINDER_INTERVAL:
            self._oauth_last_reminder = now
            logger.warning("OAuth usage still unavailable after %d attempt(s) over %s: %s",
                           self._oauth_failures,
                           format_duration(self._oauth_failed_since),
                           reason)

    def collect_openai(self) -> OpenAISnapshot:
        """Collect fresh usage data from OpenAI/Codex."""
        snapshot = OpenAISnapshot(timestamp=datetime.now())
        api_failed = False

        # Fetch API usage data (rate limits)
        try:
            openai_data = fetch_openai_usage()
            if openai_data.is_valid:
                snapshot.session_percent = openai_data.session_percent
                snapshot.session_reset = openai_data.session_reset
                snapshot.session_available = openai_data.has_session_window
                snapshot.session_resets_at = openai_data.five_hour.resets_at if openai_data.five_hour else None
                snapshot.weekly_percent = openai_data.weekly_percent
                snapshot.weekly_reset = openai_data.weekly_reset
                snapshot.weekly_resets_at = openai_data.weekly.resets_at if openai_data.weekly else None
                snapshot.session_window_hours = _window_hours(openai_data.five_hour, SESSION_WINDOW_HOURS)
                snapshot.weekly_window_hours = _window_hours(openai_data.weekly, WEEKLY_WINDOW_HOURS)
                snapshot.banked = openai_data.banked
                session, used, resets_at, _ = snapshot.charted_window()
                if openai_data.five_hour if session else openai_data.weekly:
                    _record_quota(quota_history.window_key("codex", session), used, resets_at,
                                  snapshot.timestamp)
                snapshot.credits_remaining = openai_data.credits_remaining
                snapshot.plan_type = openai_data.plan_type
                snapshot.available = True
            else:
                snapshot.available = False
                api_failed = True
                if openai_data.error:
                    snapshot.error_message = openai_data.error
        except Exception as e:
            snapshot.available = False
            api_failed = True
            snapshot.error_message = str(e)

        # If API failed, try to load cached data
        if api_failed:
            _, cached_openai, _ = load_cache()
            if cached_openai:
                _fall_back_to_cache(snapshot, cached_openai, _CODEX_CACHED)

        # Fetch token usage and costs from local JSONL logs: the daily series
        # ends today, so today, the month and the last 31 days are slices of it.
        try:
            series, models_used = get_codex_usage_and_models(days=DAILY_HISTORY_DAYS, end=snapshot.timestamp)
            today_usage = series[-1]
            snapshot.today_input_tokens = today_usage.input_tokens
            snapshot.today_output_tokens = today_usage.output_tokens
            snapshot.today_cached_tokens = today_usage.cached_input_tokens
            snapshot.today_reasoning_tokens = today_usage.reasoning_tokens
            snapshot.today_cost_usd = today_usage.cost_usd

            month_usage = sum(series[-snapshot.timestamp.day:], CodexTokenUsage())
            snapshot.month_input_tokens = month_usage.input_tokens
            snapshot.month_output_tokens = month_usage.output_tokens
            snapshot.month_cost_usd = month_usage.cost_usd
            snapshot.models_used = models_used

            last31 = sum(series, CodexTokenUsage())
            snapshot.last31_cost_usd = last31.cost_usd
            snapshot.last31_tokens = last31.total_tokens
            snapshot.daily_costs = [u.cost_usd for u in series]
            snapshot.pricing_source = self._pricing_source
        except Exception:
            pass  # Token counts are optional, don't fail if logs unavailable

        # Save to cache on successful API fetch
        if not api_failed:
            save_cache(openai=snapshot)

        return snapshot

    def collect_deepseek(self) -> DeepSeekSnapshot:
        """Collect DeepSeek balance and spend from the signed-in session.

        The two calls fail independently, so a summary that times out still
        leaves the usage figures standing and vice versa.
        """
        snapshot = DeepSeekSnapshot(timestamp=datetime.now())
        today = snapshot.timestamp.date()
        balance_fresh = False
        usage_fresh = False

        token = deepseek_auth.discover_user_token()

        if not token:
            # Nothing signed in. Return an empty snapshot rather than replaying
            # the cache: stale values here would look like live data, which is
            # exactly what someone sees after signing out.
            snapshot.error_message = "Not signed in"
            snapshot.usage_error = "Not signed in"
            return snapshot

        # One rate table per refresh, resolved on this thread the first time an amount that is
        # not in USD needs it and passed down, so no conversion goes to the network on its own.
        rates = _LazyRates()

        usage = fetch_usage(token.value, today)
        if usage.available:
            self._apply_usage(snapshot, usage, today, rates)
            snapshot.usage_fetched_at = snapshot.timestamp
            usage_fresh = True
        else:
            snapshot.usage_error = usage.error or "Usage unavailable"

        # The session summary is the only source of the balance and the
        # lifetime total, so a signed-in session supplies everything.
        summary = fetch_summary(token.value, rates)
        if summary.available:
            snapshot.balance_available = True
            snapshot.balance_usable = summary.total > 0
            snapshot.balance_total = summary.total
            snapshot.balance_topped_up = summary.topped_up
            snapshot.balance_granted = summary.granted
            snapshot.balance_currency = summary.currency
            snapshot.error_message = None
            snapshot.balance_fetched_at = snapshot.timestamp
            balance_fresh = True
            quota_history.append("deepseek", snapshot.balance_total, now=snapshot.timestamp)
            if summary.total_cost_available:
                snapshot.total_cost_usd = summary.total_cost
                snapshot.total_cost_available = True

        # Carry over whatever the last good fetch had, so a transient failure
        # does not blank the panel or evict a good cache entry.
        if not (balance_fresh and usage_fresh):
            cached, _ = load_deepseek_cache()
            carried = []
            if cached:
                if not balance_fresh and cached.balance_available:
                    _carry_cached(snapshot, cached, _DEEPSEEK_BALANCE_CACHED)
                    snapshot.error_message = None
                    carried.append(cached.balance_fetched_at)
                if not usage_fresh and cached.usage_available:
                    _carry_cached(snapshot, cached, _DEEPSEEK_USAGE_CACHED)
                    snapshot.usage_error = None
                    carried.append(cached.usage_fetched_at)
            # Anything shown from the cache is stale, whether or not the other
            # half refreshed in this pass, and as old as the oldest half carried.
            if carried:
                snapshot.is_stale = True
                snapshot.stale_since = min((at for at in carried if at), default=None)

        # Only a snapshot carrying something fresh is worth persisting
        if balance_fresh or usage_fresh:
            save_cache(deepseek=snapshot)

        return snapshot

    def _apply_usage(self, snapshot: DeepSeekSnapshot, usage, today, rates=None) -> None:
        """Fold parsed platform usage into the snapshot.

        Costs stay in USD: when the platform reports another currency (CNY for
        some accounts) the whole set is scaled once at this boundary.
        """
        currency = (usage.currency or "USD").upper()
        factor = to_usd(1.0, currency, rates) if currency != "USD" else 1.0

        days = last_n_days(usage.days, today, DAILY_HISTORY_DAYS)
        week = days[-7:]
        month = month_days(usage.days, today)
        previous = previous_month_days(usage.days, today)

        snapshot.usage_available = True
        snapshot.usage_currency = currency

        # The chart runs the same 31 days as the other engines' charts.
        snapshot.daily_costs = [d.cost * factor for d in days]
        snapshot.daily_tokens = [d.tokens for d in days]
        snapshot.daily_requests = [d.requests for d in days]
        snapshot.daily_dates = [d.date for d in days]

        snapshot.last7_cost_usd = sum(d.cost for d in week) * factor
        snapshot.last7_tokens = sum(d.tokens for d in week)

        snapshot.today_cost_usd = week[-1].cost * factor
        snapshot.today_tokens = week[-1].tokens

        snapshot.month_cost_usd = sum(d.cost for d in month) * factor
        snapshot.month_tokens = sum(d.tokens for d in month)

        snapshot.prev_month_cost_usd = sum(d.cost for d in previous) * factor
        snapshot.prev_month_tokens = sum(d.tokens for d in previous)

        snapshot.models_used = [
            ModelUsage(model=m.model, cost_usd=m.cost * factor, message_count=0)
            for m in usage.models
        ]

    def collect_antigravity(self, force: bool = False) -> AntigravitySnapshot:
        """Collect Google Antigravity quotas and local conversation DB usage."""
        snapshot = AntigravitySnapshot(timestamp=datetime.now())
        api_failed = False

        try:
            ag_data = fetch_antigravity_usage(force=True) if force else fetch_antigravity_usage()
            if ag_data.is_valid:
                if ag_data.from_cooldown and ag_data.fetched_at is not None:
                    snapshot.timestamp = ag_data.fetched_at
                snapshot.session_percent = ag_data.session_percent
                snapshot.session_reset = ag_data.session_reset
                snapshot.session_available = ag_data.has_session_window
                snapshot.session_resets_at = ag_data.five_hour.resets_at if ag_data.five_hour else None
                snapshot.weekly_percent = ag_data.weekly_percent
                snapshot.weekly_reset = ag_data.weekly_reset
                snapshot.weekly_resets_at = ag_data.weekly.resets_at if ag_data.weekly else None
                snapshot.session_window_hours = _window_hours(ag_data.five_hour, SESSION_WINDOW_HOURS)
                snapshot.weekly_window_hours = _window_hours(ag_data.weekly, WEEKLY_WINDOW_HOURS)
                snapshot.extra_buckets = ag_data.extra_buckets
                snapshot.plan_type = ag_data.plan_type
                snapshot.email = ag_data.email
                if not ag_data.from_cooldown:
                    session, used, resets_at, _ = snapshot.charted_window()
                    if ag_data.five_hour if session else ag_data.weekly:
                        _record_quota(quota_history.window_key("antigravity", session), used, resets_at,
                                      snapshot.timestamp)
                snapshot.available = True
                if self._antigravity_error is not None:
                    logger.info("Antigravity usage recovered")
                    self._antigravity_error = None
            else:
                snapshot.available = False
                api_failed = True
                snapshot.email = ag_data.email
                snapshot.plan_type = ag_data.plan_type
                if ag_data.error:
                    snapshot.error_message = ag_data.error
                if ag_data.error == "Sign in to Google in Settings":
                    self._antigravity_error = None
                else:
                    reason = ag_data.error or "unknown error"
                    if reason != self._antigravity_error:
                        self._antigravity_error = reason
                        logger.warning("Antigravity usage unavailable: %s", reason)
        except Exception as e:
            snapshot.available = False
            api_failed = True
            snapshot.error_message = str(e)
            reason = str(e) or type(e).__name__
            if reason != self._antigravity_error:
                self._antigravity_error = reason
                logger.warning("Antigravity usage unavailable: %s", reason)

        not_signed_in = (ag_data.error == "Sign in to Google in Settings") if api_failed and "ag_data" in locals() else False
        if api_failed and not not_signed_in:
            cached_ag, _ = load_antigravity_cache()
            if cached_ag:
                _fall_back_to_cache(snapshot, cached_ag, _ANTIGRAVITY_CACHED)

        try:
            local = get_antigravity_local_usage(days=DAILY_HISTORY_DAYS, end=snapshot.timestamp)
            snapshot.today_tokens = local.today_tokens
            snapshot.month_tokens = local.month_tokens
            snapshot.today_cost_usd = local.today_cost_usd
            snapshot.month_cost_usd = local.month_cost_usd
            snapshot.last31_cost_usd = local.last31_cost_usd
            snapshot.last31_tokens = local.last31_tokens
            snapshot.daily_costs = local.daily_costs
            snapshot.models_used = local.models_used
            snapshot.pricing_source = self._pricing_source
            snapshot.logs_available = local.logs_available
        except Exception:
            pass  # Local DB stats are optional; keep quota data even if DB scan fails

        if not api_failed:
            save_cache(antigravity=snapshot)

        return snapshot

    @staticmethod
    def _isolated(name: str, collect, cached, unavailable):
        """One provider's snapshot from `collect()`. If that raises, the traceback is
        logged and the provider shows its cached snapshot (the loader marks it stale),
        else `unavailable()`, so one provider's failure leaves the others updating."""
        try:
            return collect()
        except Exception:
            logger.exception("%s refresh failed", name)
            return cached() or unavailable()

    def _engine_on(self, flag: str) -> bool:
        """Whether Settings has the engine switched on."""
        return getattr(self._config, flag, True)

    def collect_combined(self, force: bool = False) -> CombinedSnapshot:
        """Collect data from Claude, OpenAI/Codex, DeepSeek and Antigravity, each on its own.

        An engine switched off in Settings is not collected at all: no request, no log
        parse, no cache write, no history line. Its snapshot is None, which every
        consumer already reads as "nothing to show"."""
        claude_on = self._engine_on("claude_enabled")
        codex_on = self._engine_on("codex_enabled")
        deepseek_on = self._engine_on("deepseek_enabled")
        antigravity_on = self._engine_on("antigravity_enabled")

        # Refresh price tables first so all local-log parsers use the same rates.
        if claude_on or codex_on or antigravity_on:
            try:
                self._pricing_source = "models.dev" if model_catalog.apply() else "bundled"
            except Exception:
                logger.exception("Price table refresh failed, using the bundled prices")
                self._pricing_source = "bundled"

        # The panel is told in words, never with the exception's text: it can hold a URL.
        failed = "Refresh failed, see the log"
        claude_snapshot = self._isolated(
            "Claude", self.collect, lambda: load_cache()[0],
            lambda: UsageSnapshot(timestamp=datetime.now(), cli_available=False,
                                  logs_available=False, error_message=failed)) if claude_on else None
        openai_snapshot = self._isolated(
            "Codex", self.collect_openai, lambda: load_cache()[1],
            lambda: OpenAISnapshot(timestamp=datetime.now(), error_message=failed)) if codex_on else None
        deepseek_snapshot = self._isolated(
            "DeepSeek", self.collect_deepseek, lambda: load_deepseek_cache()[0],
            lambda: DeepSeekSnapshot(timestamp=datetime.now(), error_message=failed,
                                     usage_error=failed)) if deepseek_on else None
        antigravity_snapshot = self._isolated(
            "Antigravity",
            (lambda: self.collect_antigravity(force=True)) if force else self.collect_antigravity,
            lambda: load_antigravity_cache()[0],
            lambda: AntigravitySnapshot(timestamp=datetime.now(), error_message=failed)) if antigravity_on else None

        return CombinedSnapshot(
            claude=claude_snapshot,
            openai=openai_snapshot,
            deepseek=deepseek_snapshot,
            antigravity=antigravity_snapshot,
            active_engine=self._active_engine,
            timestamp=datetime.now(),
        )

    def set_active_engine(self, engine: Engine) -> None:
        """Set the active engine for display."""
        self._active_engine = engine

    @property
    def active_engine(self) -> Engine:
        """Get the currently active engine."""
        return self._active_engine
