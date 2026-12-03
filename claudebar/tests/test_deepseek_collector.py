"""How the collector assembles a DeepSeek snapshot from the platform session."""

from datetime import date, datetime, timedelta

import currency
import data_collector as dc
import deepseek_usage as du
from tests import test_deepseek_usage as du_tests


def fixed_rates(monkeypatch):
    """Pin exchange rates so conversion assertions are deterministic (and no fetch is tried)."""
    monkeypatch.setattr(dc, "get_exchange_rates",
                        lambda: currency.ExchangeRates(rates=dict(currency.FALLBACK_RATES),
                                                       timestamp=datetime.now(), source="test"))


def isolate(monkeypatch, usage=None, summary=None, cached=None, signed_in=True):
    """Replace the network, the credential and the cache."""
    fixed_rates(monkeypatch)
    token = dc.deepseek_auth.Credential("tok", "saved") if signed_in else None
    monkeypatch.setattr(dc.deepseek_auth, "discover_user_token", lambda: token)
    monkeypatch.setattr(dc, "fetch_usage", lambda token, today: usage or du.UsageData(error="no usage"))
    monkeypatch.setattr(dc, "fetch_summary",
                        lambda token, rates=None: summary or du.AccountSummary(error="no summary"))
    monkeypatch.setattr(dc, "save_cache", lambda **kwargs: None)
    monkeypatch.setattr(dc, "load_deepseek_cache", lambda: (cached, None))


def day(iso, cost=0.0, tokens=0, requests=0, hit=0, out=0):
    return du.DayUsage(date=iso, cost=cost, tokens=tokens, requests=requests,
                       cache_hit=hit, output=out)


def summary(**kw):
    base = dict(available=True, currency="USD", topped_up=14.58, granted=0.0,
                total_cost=15.42, total_cost_available=True)
    base.update(kw)
    return du.AccountSummary(**base)


class TestSignedOut:
    """With nothing signed in the panel shows nothing. Replaying the cache
    would look like live data, which is what someone sees right after signing
    out, so the credential is checked before any fallback runs."""

    def test_no_token_reports_not_signed_in(self, monkeypatch):
        fixed_rates(monkeypatch)
        isolate(monkeypatch, signed_in=False)
        snap = dc.DataCollector().collect_deepseek()
        assert not snap.balance_available
        assert not snap.usage_available
        assert snap.error_message == "Not signed in"

    def test_no_token_ignores_a_populated_cache(self, monkeypatch):
        from models import DeepSeekSnapshot
        fixed_rates(monkeypatch)
        cached = DeepSeekSnapshot(balance_available=True, balance_usable=True,
                                  balance_total=99.99, usage_available=True,
                                  today_cost_usd=5.0, month_cost_usd=50.0,
                                  daily_costs=[1.0, 2.0, 3.0])
        isolate(monkeypatch, cached=cached, signed_in=False)

        snap = dc.DataCollector().collect_deepseek()
        assert snap.balance_total == 0.0
        assert snap.month_cost_usd == 0.0
        assert snap.daily_costs == []
        assert not snap.is_stale


class TestCurrencyNormalisation:
    """Every cost field is USD, so a CNY account must not render a CNY figure
    behind a dollar sign."""

    def test_cny_usage_costs_are_converted(self, monkeypatch):
        fixed_rates(monkeypatch)
        today = date.today().isoformat()
        isolate(monkeypatch, usage=du.UsageData(available=True, currency="CNY",
                                                days=[day(today, cost=7.10)]))
        snap = dc.DataCollector().collect_deepseek()
        assert snap.usage_available
        assert round(snap.today_cost_usd, 4) == 1.0

    def test_a_summary_balance_is_already_usd(self, monkeypatch):
        """fetch_summary normalises to USD itself, so the collector copies the
        figure straight through and keeps the reported currency as a label."""
        fixed_rates(monkeypatch)
        isolate(monkeypatch, summary=summary(currency="CNY", topped_up=10.0, granted=0.0))
        snap = dc.DataCollector().collect_deepseek()
        assert round(snap.balance_total, 3) == 10.0
        assert snap.balance_currency == "CNY"


class TestAssembly:
    def test_windows_are_filled_from_the_day_buckets(self, monkeypatch):
        fixed_rates(monkeypatch)
        today = date.today()
        earlier = today - timedelta(days=10)
        days = [day(today.isoformat(), cost=1.0, tokens=100, requests=5),
                day(earlier.isoformat(), cost=2.0, tokens=200, requests=6)]
        isolate(monkeypatch, usage=du.UsageData(available=True, days=days))
        snap = dc.DataCollector().collect_deepseek()

        assert snap.today_cost_usd == 1.0
        assert snap.today_tokens == 100
        assert len(snap.daily_costs) == 31         # the chart's 31 days, zero-filled
        assert snap.daily_costs[-1] == 1.0
        assert snap.daily_costs[-11] == 2.0
        assert snap.last7_cost_usd == 1.0

    def test_week_tokens_track_the_week_field(self, monkeypatch):
        fixed_rates(monkeypatch)
        today = date.today().isoformat()
        isolate(monkeypatch, usage=du.UsageData(available=True, days=[day(today, tokens=500)]))
        snap = dc.DataCollector().collect_deepseek()
        assert snap.week_tokens == snap.last7_tokens == 500

    def test_top_model_comes_from_the_month_totals(self, monkeypatch):
        fixed_rates(monkeypatch)
        today = date.today().isoformat()
        usage = du.UsageData(available=True, days=[day(today, cost=1.0)],
                             models=[du.ModelTotal("deepseek-flash", 9.0, 100),
                                     du.ModelTotal("deepseek-v4-pro", 1.0, 10)])
        isolate(monkeypatch, usage=usage)
        snap = dc.DataCollector().collect_deepseek()
        assert snap.models_used[0].model == "deepseek-flash"

    def test_previous_month_is_totalled_separately(self, monkeypatch):
        fixed_rates(monkeypatch)
        today = date.today()
        previous = today.replace(day=1) - timedelta(days=1)
        days = [day(today.isoformat(), cost=1.0, tokens=100),
                day(previous.isoformat(), cost=4.0, tokens=400)]
        isolate(monkeypatch, usage=du.UsageData(available=True, days=days))
        snap = dc.DataCollector().collect_deepseek()

        assert snap.month_cost_usd == 1.0
        assert snap.month_tokens == 100
        assert snap.prev_month_cost_usd == 4.0
        assert snap.prev_month_tokens == 400

    def test_previous_month_costs_are_converted_too(self, monkeypatch):
        fixed_rates(monkeypatch)
        previous = date.today().replace(day=1) - timedelta(days=1)
        isolate(monkeypatch, usage=du.UsageData(available=True, currency="CNY",
                                                days=[day(previous.isoformat(), cost=7.10,
                                                          tokens=70)]))
        snap = dc.DataCollector().collect_deepseek()
        assert round(snap.prev_month_cost_usd, 4) == 1.0
        assert snap.prev_month_tokens == 70


class TestSessionSummary:
    """The account summary is the only source of the balance and the lifetime
    total, so it is what makes a signed-in session self-sufficient."""

    def test_token_supplies_balance_and_lifetime_spend(self, monkeypatch):
        fixed_rates(monkeypatch)
        today = date.today().isoformat()
        isolate(monkeypatch, usage=du.UsageData(available=True, days=[day(today, cost=1.0)]),
                summary=summary())
        snap = dc.DataCollector().collect_deepseek()
        assert snap.balance_available
        assert round(snap.balance_total, 2) == 14.58
        assert snap.balance_usable                     # a positive balance is usable
        assert snap.usage_available
        assert snap.total_cost_available
        assert round(snap.total_cost_usd, 2) == 15.42

    def test_an_empty_balance_is_not_usable(self, monkeypatch):
        fixed_rates(monkeypatch)
        isolate(monkeypatch, summary=summary(topped_up=0.0, granted=0.0))
        snap = dc.DataCollector().collect_deepseek()
        assert snap.balance_available
        assert not snap.balance_usable
        assert snap.balance_message == "Add credits"

    def test_lifetime_total_is_optional(self, monkeypatch):
        fixed_rates(monkeypatch)
        today = date.today().isoformat()
        isolate(monkeypatch, usage=du.UsageData(available=True, days=[day(today, cost=1.0)]),
                summary=summary(total_cost_available=False))
        snap = dc.DataCollector().collect_deepseek()
        assert snap.balance_available
        assert not snap.total_cost_available

    def test_usage_survives_a_failed_summary(self, monkeypatch):
        fixed_rates(monkeypatch)
        today = date.today().isoformat()
        isolate(monkeypatch, usage=du.UsageData(available=True, days=[day(today, cost=1.0)]))
        snap = dc.DataCollector().collect_deepseek()
        assert snap.usage_available
        assert not snap.balance_available


class TestCacheFallback:
    """The cache covers a transient failure, never a missing credential, and
    never overwrites a good entry with an empty fetch."""

    def test_a_failed_fetch_keeps_the_cached_balance(self, monkeypatch):
        from models import DeepSeekSnapshot
        fixed_rates(monkeypatch)
        cached = DeepSeekSnapshot(balance_available=True, balance_usable=True, balance_total=12.0)
        isolate(monkeypatch, cached=cached)
        snap = dc.DataCollector().collect_deepseek()
        assert snap.balance_available
        assert snap.balance_total == 12.0
        assert snap.is_stale

    def test_cached_usage_is_kept_when_the_fetch_fails(self, monkeypatch):
        from models import DeepSeekSnapshot
        fixed_rates(monkeypatch)
        cached = DeepSeekSnapshot(usage_available=True, month_cost_usd=50.0,
                                  daily_costs=[1.0, 2.0, 3.0])
        isolate(monkeypatch, cached=cached)
        snap = dc.DataCollector().collect_deepseek()
        assert snap.usage_available
        assert snap.month_cost_usd == 50.0
        assert snap.is_stale

    def test_a_month_that_failed_leaves_the_cached_usage_standing(self, monkeypatch):
        """A 429 on the current month used to come out as fresh zeros (the previous month's
        days made the fetch look complete), shown as today's figures and written over the
        good cache. Now the cached usage half stays, marked cached with its own time, and
        the balance beside it is still the fresh one."""
        from models import DeepSeekSnapshot
        fixed_rates(monkeypatch)
        usage_time = datetime.now() - timedelta(minutes=20)
        cached = DeepSeekSnapshot(usage_available=True, today_cost_usd=5.0, month_cost_usd=50.0,
                                  daily_costs=[1.0, 2.0, 3.0], usage_fetched_at=usage_time)
        isolate(monkeypatch, summary=summary(), cached=cached)
        saved = []
        monkeypatch.setattr(dc, "save_cache", lambda **kwargs: saved.append(kwargs["deepseek"]))

        today = date.today()
        previous = today.replace(day=1) - timedelta(days=1)

        def fake_get(url, headers):
            if f"month={today.month}&" in url:
                return None, "Rate limited"
            payload = (du_tests.amount_payload([(previous.strftime("%Y%m%d"), du_tests.DAY_ROWS)])
                       if "amount" in url
                       else du_tests.cost_payload([(previous.strftime("%Y%m%d"), du_tests.DAY_COST)]))
            return payload, None

        monkeypatch.setattr(dc, "fetch_usage", du.fetch_usage)
        monkeypatch.setattr(du, "_get", fake_get)

        snap = dc.DataCollector().collect_deepseek()

        assert snap.usage_available and snap.today_cost_usd == 5.0 and snap.month_cost_usd == 50.0
        assert snap.is_stale and snap.stale_since == usage_time
        assert snap.usage_fetched_at == usage_time
        assert snap.balance_available and snap.balance_fetched_at == snap.timestamp
        (written,) = saved
        assert written.month_cost_usd == 50.0 and written.usage_fetched_at == usage_time

    def test_the_cached_previous_month_comes_back_too(self, monkeypatch):
        from models import DeepSeekSnapshot
        fixed_rates(monkeypatch)
        cached = DeepSeekSnapshot(usage_available=True, prev_month_cost_usd=12.5,
                                  prev_month_tokens=1250)
        isolate(monkeypatch, cached=cached)
        snap = dc.DataCollector().collect_deepseek()
        assert snap.prev_month_cost_usd == 12.5
        assert snap.prev_month_tokens == 1250
        assert snap.is_stale

    def test_a_carried_half_keeps_its_own_age(self, monkeypatch):
        """Usage fetched now, balance carried from three days ago: the panel
        says three days, and the balance is not re-stamped as fresh when this
        snapshot is saved (verification P5)."""
        from models import DeepSeekSnapshot
        fixed_rates(monkeypatch)
        old = datetime.now() - timedelta(days=3)
        cached = DeepSeekSnapshot(balance_available=True, balance_usable=True,
                                  balance_total=12.0, balance_fetched_at=old)
        today = date.today().isoformat()
        isolate(monkeypatch, cached=cached,
                usage=du.UsageData(available=True, currency="USD", days=[day(today, cost=1.0)]))
        snap = dc.DataCollector().collect_deepseek()
        assert snap.stale_since == old
        assert snap.balance_fetched_at == old
        assert snap.usage_fetched_at == snap.timestamp


class TestCacheRoundTrip:
    """The previous month has to survive a save and a load, and a cache written
    by an older build has no such key at all."""

    def test_previous_month_survives_a_round_trip(self, monkeypatch, tmp_path):
        import snapshot_cache
        from models import DeepSeekSnapshot
        monkeypatch.setattr(snapshot_cache, "get_cache_path",
                            lambda: tmp_path / "snapshot_cache.json")
        snapshot_cache.save_cache(deepseek=DeepSeekSnapshot(
            usage_available=True, prev_month_cost_usd=12.5, prev_month_tokens=1250))

        loaded, _ = snapshot_cache.load_deepseek_cache()
        assert loaded.prev_month_cost_usd == 12.5
        assert loaded.prev_month_tokens == 1250

    def test_a_cache_without_the_key_still_loads(self, monkeypatch, tmp_path):
        import json
        import snapshot_cache
        path = tmp_path / "snapshot_cache.json"
        monkeypatch.setattr(snapshot_cache, "get_cache_path", lambda: path)
        path.write_text(json.dumps({"deepseek": {"usage_available": True, "month_cost_usd": 3.0},
                                    "deepseek_cached_at": "2026-09-15T10:00:00"}),
                        encoding="utf-8")

        loaded, _ = snapshot_cache.load_deepseek_cache()
        assert loaded.month_cost_usd == 3.0
        assert loaded.prev_month_cost_usd == 0.0
        assert loaded.prev_month_tokens == 0
