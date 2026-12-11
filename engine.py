#!/usr/bin/env python3
"""Prospective paper-trading research engine. PUBLIC market reads, NEVER orders.

Event-sourced, append-only full individual records with SHA-256 hash chaining.
No retrospective price lookup, no backdating and no API credentials.
"""
import argparse
from collections import defaultdict
import datetime as dt
import gzip
import hashlib
import json
import math
from pathlib import Path
import urllib.error
import urllib.request
import signals
import learner
import entry_sampling
import universe
import friction
import outcome_stats
import temporal_evidence
import cohort_diagnostics
import opportunity_history

BASE = Path(__file__).resolve().parent
EVENTS = BASE / "data" / "events"
REPORT = BASE / "data" / "report.json"
STATE = BASE / "data" / "state.json"
LEGACY = BASE / "data" / "ledger.json"
UTC = dt.timezone.utc
SYMBOLS = universe.SYMBOLS
PROVIDERS = ("okx-swap", "bybit-linear", "binance-futures",
             "kraken-spot-proxy", "coinbase-spot-proxy")
HORIZONS = (1, 2, 4, 8, 12, 24)
START_ID = 116
NOTIONAL_USD = 10000.0
FEE_SIDE_PCT = 0.05
RESEARCH_RISK_PCT = 1.5
MAX_OPEN = 1050
MAX_PER_SYMBOL = 50
MAX_NEW_PER_RUN = 44  # Healthy paper-only quota; never bypass confirmed 15m symbol-slot uniqueness
MAX_NEW_PER_UTC_DAY = 1750
MAX_NEW_PER_SYMBOL_PER_DAY = 70
# One new OPEN per instrument symbol per frozen completed-candle signal slot.
# Ten-minute quotes are still sampled and all existing due exits still close.
SIGNAL_SLOT_SECONDS = 900
MAX_QUOTE_AGE_SECONDS = 180
MAX_FUTURE_QUOTE_SKEW_SECONDS = 30
TIMELY_DELAY_SECONDS = 1800
# A skipped scheduler window must not launch another full batch of correlated trades.
SCHEDULE_DEGRADED_AFTER_MINUTES = 45
RECOVERY_MAX_NEW = 3
MIN_QUOTE_VOLUME = 2_000_000.0
HTTP_TIMEOUT = 7
PREV_ZERO = "0" * 64


def utcnow():
    return dt.datetime.now(UTC)


def stamp(value):
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def parse(value):
    result = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("timezone missing: " + value)
    return result.astimezone(UTC)


def recent_schedule_coverage(previous_report, latest_gap_minutes, limit=72):
    """Observed inter-run gaps vs nominal 10-minute slots (not GitHub uptime).

    A short streak must not erase a multi-hour outage from the diagnostics.
    A three-minute tolerance prevents minor runner/commit jitter from being
    counted as a missed slot. This is a rolling estimate, NOT an SLA.
    """
    if not 1 <= limit <= 144:
        raise ValueError("invalid scheduling history bound")
    raw = ((previous_report or {}).get("scheduling_diagnostics") or {}).get(
        "recent_observation_gaps_minutes", [])
    if not isinstance(raw, list):
        raise ValueError("INTEGRITY_FAILURE: non-list schedule gaps")
    gaps = []
    for item in raw[-(limit - 1):]:
        if (isinstance(item, bool) or not isinstance(item, (int, float)) or
                not math.isfinite(item) or item < 0):
            raise ValueError("INTEGRITY_FAILURE: invalid previous schedule gap")
        gaps.append(round(item, 3))
    if latest_gap_minutes is not None:
        if (not isinstance(latest_gap_minutes, (int, float)) or
                not math.isfinite(latest_gap_minutes) or latest_gap_minutes < 0):
            raise ValueError("INTEGRITY_FAILURE: invalid latest schedule gap")
        gaps.append(round(latest_gap_minutes, 3))
    # Very close snapshots (e.g. the queued primary cron catching up
    # immediately after a recovery job) are NOT independent ten-minute
    # intervals. Counting them as full covered slots inflated uptime.
    rapid = sum(gap < 5 for gap in gaps)
    observed_slots = len(gaps) - rapid
    missed = sum(max(0, math.ceil((gap - 3) / 10) - 1) for gap in gaps)
    expected = observed_slots + missed
    ratio = round(observed_slots / expected, 4) if expected else None
    # This is a COUNTERFACTUAL diagnostic, NOT an actual higher coverage
    # estimate. Count the number of genuinely future 10m observations
    # required until oldest missed/duplicate gaps roll out of the existing
    # 72-interval window. Never pad the canonical actual observation series.
    def strict_ratio(series):
        valid = sum(g >= 5 for g in series)
        missing = sum(max(0, math.ceil((g - 3) / 10) - 1) for g in series)
        return valid / (valid + missing) if valid + missing else None

    def future_clean_slots_to_reach(target):
        if len(gaps) != limit:
            return None
        for future in range(limit+1):
            simulated = (gaps[future:] + [10.0]*future)
            projected = strict_ratio(simulated)
            if projected is not None and projected >= target:
                return future
        return None

    # Separate shorter windows expose genuine recovery progress without
    # erasing missed slots from the strict 72-interval primary metric.
    def interval_ratio(last_n):
        recent = gaps[-last_n:]
        observed = sum(g >= 5 for g in recent)
        missing = sum(max(0, math.ceil((g - 3) / 10) - 1) for g in recent)
        return round(observed/(observed+missing),4) if observed+missing else None
    return {
        "last_12_observed_gap_coverage": interval_ratio(12),
        "last_36_observed_gap_coverage": interval_ratio(36),
        "coverage_windows_are_diagnostics_only": True,
        "clean_future_10m_intervals_to_reach_90pct": future_clean_slots_to_reach(0.90),
        "clean_future_10m_intervals_to_reach_95pct": future_clean_slots_to_reach(0.95),
        "coverage_recovery_projection_is_counterfactual": True,
        "recent_observation_gaps_minutes": gaps,
        "recent_observed_intervals": len(gaps),
        "estimated_distinct_10m_observation_intervals": observed_slots,
        "near_duplicate_fast_intervals": rapid,
        "estimated_missed_10m_slots": missed,
        "estimated_10m_slot_coverage": ratio,
        "max_observed_gap_minutes": max(gaps) if gaps else None,
        "target_minutes": 10,
        "jitter_tolerance_minutes": 3,
        "note": "Rolling proxy from persisted report gaps; intervals shorter than 5m do NOT count as separate covered 10m slots; NOT guaranteed cron or exchange fills",
    }


def prospective_entry_budget(requested, coverage, recovery=False):
    """Quality-first throttle only on NEW paper positions, never on due exits.

    A poor scheduler cannot produce trustworthy 1h/2h outcome observations;
    spawning 14 correlated trades each run would mostly create excluded late
    samples. Rolling coverage needs >=12 observed intervals before acting.
    """
    if requested < 0:
        raise ValueError("invalid requested paper experiment count")
    if recovery:
        return min(requested, RECOVERY_MAX_NEW), "recovery_gap"
    n = coverage.get("recent_observed_intervals", 0)
    ratio = coverage.get("estimated_10m_slot_coverage")
    if n < 12 or ratio is None:
        return requested, "collect_scheduler_baseline"
    if not 0 <= ratio <= 1:
        raise ValueError("INTEGRITY_FAILURE: invalid estimated schedule coverage")
    if ratio < 0.40:
        return min(requested, 5), "severe_scheduler_coverage"
    if ratio < 0.75:
        return min(requested, 12), "degraded_scheduler_coverage"
    if ratio < 0.90:
        return min(requested, 20), "recovering_scheduler_coverage"
    return min(requested, MAX_NEW_PER_RUN), "healthy_scheduler_coverage"


def sampling_horizons(coverage):
    """Predeclared timing-quality policy for NEW experiments only.

    Poor GitHub scheduler coverage makes short fixed horizons more likely
    to close late. Preserve the same signal/control allocator, but select
    longer horizons until actual interval coverage improves. The entire
    policy is recorded in each new immutable OPEN event.
    """
    count=coverage.get("estimated_distinct_10m_observation_intervals",
                       coverage.get("recent_observed_intervals",0))
    ratio=coverage.get("estimated_10m_slot_coverage")
    if (isinstance(count,bool) or not isinstance(count,int) or count<0):
        raise ValueError("INTEGRITY_FAILURE: invalid independent interval count")
    if count<12 or ratio is None:
        return HORIZONS, "initial_observation_baseline"
    if (isinstance(ratio,bool) or not isinstance(ratio,(int,float)) or
            not math.isfinite(ratio) or not 0<=ratio<=1):
        raise ValueError("INTEGRITY_FAILURE: invalid schedule coverage")
    if ratio<0.4:
        return (4,8,12,24), "low_cadence_4h_plus"
    if ratio<0.75:
        return (2,4,8,12,24), "degraded_cadence_2h_plus"
    return HORIZONS, "all_horizons_adequate_cadence"


def positive(value):
    v = float(value)
    if v <= 0 or not math.isfinite(v):
        raise ValueError("price or volume must be positive finite number")
    return v


def request_json(url):
    req = urllib.request.Request(
        url, headers={"User-Agent": "CryptoStrategyLab-PaperOnly/3.0",
                      "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        return json.load(resp)


def quote(symbol, provider, clock=utcnow, requester=request_json):
    """One public snapshot; no historical data, no orders and no price invention."""
    observed = clock()
    bid_px = ask_px = None
    if provider == "bybit-linear":
        raw = requester("https://api.bybit.com/v5/market/tickers?category=linear&symbol=" + symbol + "USDT")
        if str(raw.get("retCode")) != "0" or not raw.get("result", {}).get("list"):
            raise ValueError("Bybit missing ticker")
        item = raw["result"]["list"][0]
        px = positive(item["lastPrice"])
        pct = float(item["price24hPcnt"]) * 100
        volume = float(item.get("turnover24h", 0))
        market_type, instrument = "perpetual", symbol + "USDT"
        bid_px, ask_px = item.get("bid1Price"), item.get("ask1Price")
    elif provider == "okx-swap":
        raw = requester("https://www.okx.com/api/v5/market/ticker?instId=" + symbol + "-USDT-SWAP")
        if raw.get("code") != "0" or not raw.get("data"):
            raise ValueError("OKX missing ticker")
        item = raw["data"][0]
        px = positive(item["last"])
        pct = (px / positive(item["open24h"]) - 1) * 100
        # volCcy24h usually base units; convert to approximate quote notional.
        volume = float(item.get("volCcy24h") or 0) * px
        observed = dt.datetime.fromtimestamp(int(item["ts"]) / 1000, UTC)
        market_type, instrument = "perpetual", symbol + "-USDT-SWAP"
        bid_px, ask_px = item.get("bidPx"), item.get("askPx")
    elif provider == "binance-futures":
        raw = requester("https://fapi.binance.com/fapi/v1/ticker/24hr?symbol=" + symbol + "USDT")
        px = positive(raw["lastPrice"])
        pct = float(raw["priceChangePercent"])
        volume = float(raw.get("quoteVolume", 0))
        observed = dt.datetime.fromtimestamp(int(raw["closeTime"]) / 1000, UTC)
        market_type, instrument = "perpetual", symbol + "USDT"
    elif provider == "kraken-spot-proxy":
        mapping = {"BTC": "XBTUSD"}
        pair = mapping.get(symbol, symbol + "USD")
        raw = requester("https://api.kraken.com/0/public/Ticker?pair=" + pair)
        if raw.get("error") or not raw.get("result"):
            raise ValueError("Kraken missing ticker")
        item = next(iter(raw["result"].values()))
        px = positive(item["c"][0])
        pct = (px / positive(item["o"]) - 1) * 100
        volume = float(item["v"][1]) * px
        market_type, instrument = "spot_proxy", pair
        bid_px = item.get("b", [None])[0]
        ask_px = item.get("a", [None])[0]
    elif provider == "coinbase-spot-proxy":
        pair = symbol + "-USD"
        raw = requester("https://api.exchange.coinbase.com/products/" + pair + "/stats")
        px = positive(raw["last"])
        pct = (px / positive(raw["open"]) - 1) * 100
        volume = float(raw["volume"]) * px
        market_type, instrument = "spot_proxy", pair
    else:
        raise ValueError("unknown market provider: " + provider)
    after = clock()
    age = (after - observed).total_seconds()
    if age < -30 or age > MAX_QUOTE_AGE_SECONDS:
        raise ValueError("stale or future quote, age=" + str(round(age)))
    if abs(pct) > 95 or not math.isfinite(pct) or not math.isfinite(volume) or volume < 0:
        raise ValueError("invalid change/volume")
    period = "UTC-day-open-to-now" if provider == "kraken-spot-proxy" else "provider-24h-window"
    return {"symbol": symbol, "price": px, "pct24h": pct,
            "price_change_reference": period,
            "quote_volume_24h": volume, "observed_at": stamp(observed),
            "provider": provider, "market_type": market_type,
            "instrument": instrument,
            "spread_pct_observed": friction.observed_spread_pct(bid_px,ask_px)}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False)


def seal(seq, prev_hash, kind, record):
    raw = {"seq": seq, "prev_hash": prev_hash, "kind": kind, "record": record}
    return dict(raw, hash=hashlib.sha256(canonical(raw).encode("utf-8")).hexdigest())


def validate_open(r):
    mandatory = ("id", "created_at", "evaluate_at", "symbol", "strategy",
                 "provider", "market_type", "instrument", "entry_observed_at",
                 "entry_price", "horizon_hours", "side", "research_risk_pct", "notional_usd")
    for key in mandatory:
        if key not in r:
            raise ValueError("INTEGRITY_FAILURE missing OPEN field " + key)
    if r["status"] != "OPEN" or r["side"] not in ("LONG", "SHORT"):
        raise ValueError("INTEGRITY_FAILURE invalid OPEN status or side")
    if not r["id"].startswith("LAB-") or not r["id"][4:].isdigit():
        raise ValueError("INTEGRITY_FAILURE invalid ID")
    if parse(r["evaluate_at"]) <= parse(r["created_at"]):
        raise ValueError("INTEGRITY_FAILURE nonprospective evaluation")
    if parse(r["entry_observed_at"]) > parse(r["created_at"]):
        raise ValueError("INTEGRITY_FAILURE entry observation in future")
    if r["horizon_hours"] not in HORIZONS or r["provider"] not in PROVIDERS:
        raise ValueError("INTEGRITY_FAILURE unsupported horizon/provider")
    if r["market_type"] != ("perpetual" if "proxy" not in r["provider"] else "spot_proxy"):
        raise ValueError("INTEGRITY_FAILURE mislabeled instrument")
    if r["symbol"] not in SYMBOLS:
        raise ValueError("INTEGRITY_FAILURE unknown asset")
    instrument_by_venue = {
        "bybit-linear": r["symbol"]+"USDT",
        "binance-futures": r["symbol"]+"USDT",
        "okx-swap": r["symbol"]+"-USDT-SWAP",
        "kraken-spot-proxy": "XBTUSD" if r["symbol"]=="BTC" else r["symbol"]+"USD",
        "coinbase-spot-proxy": r["symbol"]+"-USD"}
    if r["instrument"] != instrument_by_venue[r["provider"]]:
        raise ValueError("INTEGRITY_FAILURE instrument/provider mismatch")
    positive(r["entry_price"]); positive(r["research_risk_pct"])
    if abs((parse(r["evaluate_at"])-parse(r["created_at"])).total_seconds()
           - r["horizon_hours"]*3600) > 0.001:
        raise ValueError("INTEGRITY_FAILURE horizon was retroactively moved")
    if abs(r["notional_usd"] - NOTIONAL_USD) > 1e-8:
        raise ValueError("INTEGRITY_FAILURE changed research notional")
    if abs(r["fee_per_side_pct"] - FEE_SIDE_PCT) > 1e-8:
        raise ValueError("INTEGRITY_FAILURE changed research fee")
    if "friction_stress" in r:
        m=r["friction_stress"]
        if (not isinstance(m,dict) or m.get("version")!=friction.VERSION or
            m.get("description")!="hypothetical crossing and impact stress, NOT a real fill"):
            raise ValueError("INTEGRITY_FAILURE invalid friction scenario version")
        if (not isinstance(m.get("assumed_round_trip_extra_pct"),(int,float)) or
            not 0<=m["assumed_round_trip_extra_pct"]<=friction.MAX_ROUND_TRIP_EXTRA_PCT):
            raise ValueError("INTEGRITY_FAILURE invalid friction scenario value")


def validate_close(prior, record):
    """Recompute all stored outcomes to detect tampering even with a rebuilt hash."""
    if parse(record["resolved_at"]) < parse(record["exit_observed_at"]):
        raise ValueError("INTEGRITY_FAILURE closure timestamp precedes price observation")
    observed_delay = int((parse(record["exit_observed_at"])-parse(prior["evaluate_at"])).total_seconds())
    if record["delay_seconds"] != observed_delay or observed_delay < 0:
        raise ValueError("INTEGRITY_FAILURE outcome delay mismatch")
    signed = (positive(record["exit_price"])/positive(prior["entry_price"])-1)*100
    signed *= 1 if prior["side"]=="LONG" else -1
    fees = prior["notional_usd"] * 2 * FEE_SIDE_PCT / 100
    pnl = prior["notional_usd"]*signed/100 - fees
    nr = (signed-2*FEE_SIDE_PCT)/prior["research_risk_pct"]
    if (abs(record["signed_return_pct"]-signed)>1e-6 or
        abs(record["fee_round_trip_usd"]-fees)>1e-6 or
        abs(record["net_pnl_usd"]-pnl)>1e-4 or
        abs(record["normalized_R"]-nr)>1e-6):
        raise ValueError("INTEGRITY_FAILURE outcome arithmetic mismatch")
    expected="WIN" if pnl>1e-7 else "LOSS" if pnl< -1e-7 else "BREAKEVEN"
    if record["outcome"]!=expected:
        raise ValueError("INTEGRITY_FAILURE outcome label mismatch")
    if record.get("late_excluded") != (observed_delay > TIMELY_DELAY_SECONDS):
        raise ValueError("INTEGRITY_FAILURE delayed-sample inclusion mismatch")
    if "friction_stress" in prior:
        expected_stress=friction.scenario(signed,prior["notional_usd"],
            prior["research_risk_pct"],prior["friction_stress"]["assumed_round_trip_extra_pct"])
        if any(key not in record or abs(record[key]-value)>1e-4
               for key,value in expected_stress.items()):
            raise ValueError("INTEGRITY_FAILURE changed frozen friction-stress scenario")


def replay(base=None):
    """Validate every event and return reconstructed state. Fail closed on edits."""
    if base is None:
        base = BASE
    events = base / "data" / "events"
    records, sequence, head = {}, 0, PREV_ZERO
    event_paths = list(events.glob("????-??*.jsonl")) + list(events.glob("????-??*.jsonl.gz"))
    event_paths.sort(key=lambda item: item.name.removesuffix(".gz"))
    for path in event_paths:
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rt", encoding="utf-8") as f:
            for line_number, line in enumerate(f, 1):
                if not line.strip():
                    raise ValueError("INTEGRITY_FAILURE blank event line")
                try:
                    obj = json.loads(line)
                    expected = seal(sequence + 1, head, obj["kind"], obj["record"])
                    if obj != expected:
                        raise ValueError("hash/sequence mismatch")
                    r = obj["record"]
                    ident = r["id"]
                    if obj["kind"] == "OPEN":
                        validate_open(r)
                        if ident in records or int(ident[4:]) < START_ID:
                            raise ValueError("duplicate or legacy ID")
                        records[ident] = r
                    elif obj["kind"] == "CLOSE":
                        prior = records.get(ident)
                        if prior is None or prior["status"] != "OPEN" or r["status"] != "CLOSED":
                            raise ValueError("closing unknown/already-closed record")
                        if any(r.get(k) != v for k, v in prior.items() if k != "status"):
                            raise ValueError("CLOSE modified original OPEN record")
                        for key in ("exit_price", "exit_observed_at", "resolved_at", "delay_seconds",
                                    "net_pnl_usd", "normalized_R", "fee_round_trip_usd",
                                    "exit_provider", "exit_instrument", "outcome"):
                            if key not in r:
                                raise ValueError("missing CLOSE field: " + key)
                        if r["exit_provider"] != prior["provider"] or r["exit_instrument"] != prior["instrument"]:
                            raise ValueError("CLOSE changed venue/instrument")
                        if parse(r["exit_observed_at"]) < parse(r["evaluate_at"]):
                            raise ValueError("CLOSE uses price before evaluation")
                        validate_close(prior, r)
                        records[ident] = r
                    else:
                        raise ValueError("unsupported event kind")
                    sequence += 1
                    head = expected["hash"]
                except (KeyError, TypeError, ValueError) as exc:
                    raise ValueError("INTEGRITY_FAILURE in %s:%s: %s" % (path, line_number, exc)) from exc
    legacy = base / "data" / "ledger.json"
    if legacy.exists():
        old = json.loads(legacy.read_text(encoding="utf-8"))
        if old.get("records"):
            raise ValueError("INTEGRITY_FAILURE historic ledger not migrated; cannot run dual sources")
    next_id = max([START_ID - 1] + [int(x[4:]) for x in records]) + 1
    return records, sequence, head, next_id


def close_due(records, read_quote, moment, clock=None):
    """Close against same-venue/same-instrument observation, never historical fills."""
    outputs, late, missing = [], 0, 0
    clock = clock or (lambda: moment)
    for r in sorted(records.values(), key=lambda rec: rec["evaluate_at"]):
        if r["status"] != "OPEN" or parse(r["evaluate_at"]) > moment:
            continue
        try:
            q = read_quote(r["symbol"], r["provider"])
        except Exception:
            missing += 1
            continue
        if (q["provider"], q["instrument"], q["market_type"]) != (
                r["provider"], r["instrument"], r["market_type"]):
            missing += 1
            continue
        observed = parse(q["observed_at"])
        # A provider clock may be slightly ahead, but a materially future-dated
        # snapshot must never be used as a prospective close price.
        if (observed < parse(r["evaluate_at"]) or
                observed > moment + dt.timedelta(seconds=MAX_FUTURE_QUOTE_SKEW_SECONDS)):
            missing += 1
            continue
        signed = (q["price"] / r["entry_price"] - 1) * 100
        if r["side"] == "SHORT":
            signed *= -1
        fees = r["notional_usd"] * 2 * FEE_SIDE_PCT / 100
        pnl = r["notional_usd"] * signed / 100 - fees
        delay = int((observed - parse(r["evaluate_at"])).total_seconds())
        close = dict(r)
        close.update(status="CLOSED", exit_price=q["price"],
                     exit_observed_at=q["observed_at"], exit_provider=q["provider"],
                     exit_instrument=q["instrument"], resolved_at=stamp(max(moment, observed, clock())),
                     delay_seconds=delay, late_excluded=delay > TIMELY_DELAY_SECONDS,
                     fee_round_trip_usd=round(fees, 6), signed_return_pct=round(signed, 8),
                     net_pnl_usd=round(pnl, 6),
                     normalized_R=round((signed - 2 * FEE_SIDE_PCT) / r["research_risk_pct"], 8),
                     outcome="WIN" if pnl > 1e-7 else "LOSS" if pnl < -1e-7 else "BREAKEVEN",
                     funding_assumption_usd=0.0)
        if "friction_stress" in r:
            close.update(friction.scenario(signed,r["notional_usd"],
                         r["research_risk_pct"],r["friction_stress"]["assumed_round_trip_extra_pct"]))
        outputs.append(close)
        late += int(close["late_excluded"])
    return outputs, late, missing



def diversified_quotes(quotes, slot, prior_daily_strata=None, prior_weekly_strata=None):
    """Prioritize sparsely sampled OPEN-era strata, with no outcome hindsight.

    Balancing uses only frozen *entry* metadata from the same UTC day,
    never trade results. Even a diversified cross-section remains correlated.
    """
    buckets = defaultdict(list)
    for q in quotes:
        buckets[universe.bucket(q["symbol"], q["pct24h"], q["quote_volume_24h"])].append(q)
    for key, rows in buckets.items():
        rows.sort(key=lambda q: (
            hashlib.sha256(f"{slot}:{q['symbol']}:{key}".encode()).hexdigest(),
            q["symbol"]))
    # Balance *frozen* entry strata over an actual rolling seven-day window.
    # Neither closed PnL nor any inferred missing market period participates.
    counts=prior_daily_strata or {}
    weekly_counts=prior_weekly_strata or {}
    keys = sorted(buckets,key=lambda key: (
        weekly_counts.get(key,0),
        counts.get(key,0),
        hashlib.sha256(("%s:%s"%(slot,key)).encode()).hexdigest(),
        key))
    ordered = []
    while any(buckets.values()):
        for key in keys:
            if buckets[key]:
                ordered.append(buckets[key].pop(0))
    return ordered


def new_candidates(records, read_quote, moment, next_id, requested, advanced=None, reobserve=None, clock=None,
                   horizons=None, opportunity_audit=None):
    """Validated candle hypotheses when observable; deterministic proxy controls otherwise."""
    horizons=HORIZONS if horizons is None else tuple(horizons)
    if (not horizons or len(set(horizons))!=len(horizons) or
            any(h not in HORIZONS for h in horizons)):
        raise ValueError("invalid allowed prospective research horizons")
    # Original OPEN metadata only, regardless of later CLOSE outcomes.
    exposure_counts = entry_sampling.recent_confirmed_open_counts(records, moment)
    if opportunity_audit is not None:
        opportunity_audit.update(entry_sampling.make_opportunity_audit(requested))
        opportunity_audit["recent_7d_confirmed_open_counts"] = exposure_counts
    # Only strict multi-day TRAINING evidence can quarantine a matched arm/cell.
    # The frozen monitoring/holdout portion never selects next OPENs.
    # Do not call this on pure offline proxy fixtures without candle signals.
    learning_profile = learner.analysis(records, include_cells=True) if advanced is not None else {}
    underperformers = learning_profile.get("training_only_underperformers", [])
    negative_cells = learning_profile.get("training_negative_cells_v1", [])
    selection_profile = {
        "entry_exposure_counts_v1": exposure_counts,
        "training_only_underperformers": underperformers,
        "train_negative_arms_v1": [name for name in underperformers
                                   if name in learner.ADVANCED],
        "training_negative_policy_version": "side-horizon-training-only-v1",
        "training_negative_cells_v1": negative_cells,
    }
    if opportunity_audit is not None:
        opportunity_audit["training_only_negative_arms_v1"] = (
            selection_profile["train_negative_arms_v1"])
        opportunity_audit["training_only_quarantined_arms_v1"] = underperformers
        opportunity_audit["training_only_negative_cells_v1"] = negative_cells
        opportunity_audit["training_only_quarantined_cells_v1"] = negative_cells
    # UTC-day budgets bound public CI/storage use and avoid accidental flood
    # from repeated manual dispatches. Existing full event history remains intact.
    utc_day = moment.date()
    opened_today = [r for r in records.values()
                    if parse(r["created_at"]).date() == utc_day]
    daily_capacity = MAX_NEW_PER_UTC_DAY - len(opened_today)
    concurrent_open = sum(r["status"] == "OPEN" for r in records.values())
    open_capacity = MAX_OPEN - concurrent_open
    slots = max(0, min(requested, MAX_NEW_PER_RUN, daily_capacity, open_capacity))
    if opportunity_audit is not None:
        opportunity_audit.update({
            "daily_new_entry_quota": MAX_NEW_PER_UTC_DAY,
            "utc_day_opens_before_tick": len(opened_today),
            "utc_day_quota_remaining_before_tick": max(0,daily_capacity),
            "concurrent_open_before_tick": concurrent_open,
            "concurrent_open_remaining_before_tick": max(0,open_capacity),
            "effective_new_slots_before_signal_checks": slots,
            "no_new_entry_reason": None,
        })
    if not slots:
        if opportunity_audit is not None:
            opportunity_audit["no_new_entry_reason"] = (
                "DAILY_OPEN_QUOTA_REACHED" if daily_capacity<=0 else
                "MAX_CONCURRENT_OPEN_REACHED" if open_capacity<=0 else
                "REQUEST_OR_PER_RUN_BUDGET_ZERO")
        return []
    slot = int(moment.timestamp() // SIGNAL_SLOT_SECONDS)
    clock = clock or (lambda:moment)
    daily_by_symbol = defaultdict(int)
    sampled_symbol_slots = set()
    for r in opened_today:
        daily_by_symbol[r["symbol"]] += 1
        # Newer records freeze the exact decision slot; legacy records
        # have only actual entry creation time. Never rewrite old events.
        frozen = (r.get("evidence") or {}).get("signal_slot_utc")
        sample_time = parse(frozen) if frozen is not None else parse(r["created_at"])
        sampled_symbol_slots.add((r["symbol"],
                                  int(sample_time.timestamp() // SIGNAL_SLOT_SECONDS)))
    active_by_symbol = defaultdict(int)
    existing_signatures = set()
    for r in records.values():
        if r["status"] == "OPEN":
            active_by_symbol[r["symbol"]] += 1
            existing_signatures.add((r["symbol"], r["provider"],
                                     r["strategy"], r["horizon_hours"]))
    quotes = []
    decision_by_symbol = {}
    def set_symbol_decision(symbol, stage, outcome, **details):
        if opportunity_audit is None:
            return
        row = decision_by_symbol.get(symbol)
        if row is None:
            row = {"symbol": symbol, "stages": []}
            decision_by_symbol[symbol] = row
            opportunity_audit["symbol_decisions"].append(row)
        event = {"stage": stage, "outcome": outcome}
        event.update(details)
        row["stages"].append(event)
        row["last_stage"] = stage
        row["decision"] = outcome
        for key, value in details.items():
            row[key] = value
    for symbol in SYMBOLS:
        try:
            q = read_quote(symbol, None)
            # Source quality requires current, liquid quotes; demanding a
            # >=0.5% 24h move was an unjustified pre-filter which entirely
            # excluded quiet/range regimes from genuine 15m signal discovery.
            quote_age = (moment - parse(q["observed_at"])).total_seconds()
            if (q["quote_volume_24h"] >= MIN_QUOTE_VOLUME and
                    -MAX_FUTURE_QUOTE_SKEW_SECONDS <= quote_age <= MAX_QUOTE_AGE_SECONDS):
                quotes.append(q)
                set_symbol_decision(symbol, "quote", "ELIGIBLE_QUOTE",
                                    provider=q.get("provider"), market_type=q.get("market_type"),
                                    quote_age_seconds=round(quote_age, 3),
                                    quote_volume_24h=round(q["quote_volume_24h"], 2),
                                    pct24h=round(q["pct24h"], 6))
                if opportunity_audit is not None and abs(q["pct24h"]) < 0.5:
                    opportunity_audit["quiet_24h_quotes_admitted"] += 1
            else:
                reason = ("LOW_QUOTE_VOLUME" if q["quote_volume_24h"] < MIN_QUOTE_VOLUME
                          else "FUTURE_QUOTE_TIMESTAMP" if quote_age < -MAX_FUTURE_QUOTE_SKEW_SECONDS
                          else "STALE_QUOTE")
                set_symbol_decision(symbol, "quote", "QUOTE_REJECTED", reason=reason,
                                    provider=q.get("provider"),
                                    quote_age_seconds=round(quote_age, 3),
                                    quote_volume_24h=round(q.get("quote_volume_24h", 0), 2))
        except Exception as exc:
            set_symbol_decision(symbol, "quote", "SOURCE_UNAVAILABLE",
                                error_type=type(exc).__name__, reason=str(exc)[:120])
            continue
    # Only entry-time labels, not past wins/losses, influence stratification.
    prior_daily_strata=defaultdict(int)
    for r in opened_today:
        frozen=(r.get("evidence") or {}).get("sampling_stratum")
        if isinstance(frozen,list) and len(frozen)==3:
            prior_daily_strata[tuple(frozen)]+=1
    # Weekly sampling context is purely ORIGINAL OPEN metadata, including
    # trades that later closed or lost. No outcomes enter selection, and a
    # non-observed UTC date never becomes a fabricated training sample.
    prior_weekly_strata=defaultdict(int)
    for r in records.values():
        age=(utc_day-parse(r["created_at"]).date()).days
        if not 0 <= age < 7:
            continue
        frozen=(r.get("evidence") or {}).get("sampling_stratum")
        if isinstance(frozen,list) and len(frozen)==3:
            prior_weekly_strata[tuple(frozen)]+=1
    quotes = diversified_quotes(quotes, slot, prior_daily_strata,
                                prior_weekly_strata)
    if opportunity_audit is not None:
        opportunity_audit["eligible_quote_symbols"] = len(quotes)
        if not quotes:
            opportunity_audit["no_new_entry_reason"] = "NO_ELIGIBLE_REAL_PUBLIC_QUOTES"
    # Sampling is predominantly performance-neutral. A narrow, predeclared
    # 4:1 reduction for sufficiently persistent negative TRAINING-only arms
    # applies only in the ordinary confirmed exploration band; CTRL and
    # underobserved confirmed coverage retain their previous quotas. No
    # monitoring result or positive leaderboard is used for promotion.
    output, one_per_run = [], set()
    for rank, q in enumerate(quotes):
        if len(output) >= slots:
            for uninspected in quotes[rank:]:
                set_symbol_decision(uninspected["symbol"], "budget",
                                    "NOT_SCREENED_AFTER_BUDGET",
                                    reason="requested_new_slots_or_run_capacity_exhausted")
            break
        symbol = q["symbol"]
        if (symbol in one_per_run or
            (symbol, slot) in sampled_symbol_slots or
            daily_by_symbol[symbol] >= MAX_NEW_PER_SYMBOL_PER_DAY or
            active_by_symbol[symbol] >= MAX_PER_SYMBOL):
            if opportunity_audit is not None:
                opportunity_audit["skipped_by_symbol_slot_or_capacity"] += 1
            set_symbol_decision(symbol, "capacity", "SKIPPED_CAPACITY_OR_DUPLICATE",
                                reason="one_per_symbol_slot_or_daily_or_open_cap")
            continue
        if opportunity_audit is not None:
            opportunity_audit["screened_symbol_slots"] += 1
        # The online allocator only selects among pre-registered, observable
        # hypotheses. Controls remain available regardless of apparent results.
        move=q["pct24h"]
        baseline=[
            {"strategy":"BR-proxy-v1","side":"LONG" if move>=0 else "SHORT"},
            {"strategy":"MR-proxy-v1","side":"SHORT" if move>=0 else "LONG"},
            {"strategy":"CTRL-v1",
             "side":"LONG" if hashlib.sha256((symbol+":"+str(slot)).encode()).digest()[0]%2==0 else "SHORT"}]
        detections=[]
        if advanced is not None and q["provider"]=="okx-swap":
            if opportunity_audit is not None:
                opportunity_audit["advanced_source_checks"] += 1
            # A failed/missing OHLCV candle source is NOT equivalent to a
            # successfully checked 15m candle with no candidate. Do not
            # create even fallback probes from an unavailable candle source.
            observed_signals = advanced(symbol,q)
            if observed_signals is None:
                if opportunity_audit is not None:
                    opportunity_audit["unavailable_confirmed_candle_slots"] += 1
                set_symbol_decision(symbol, "candle", "CANDLE_UNAVAILABLE",
                                    reason="confirmed_15m_source_missing_or_invalid")
                continue
            detections = observed_signals
        # Indicator-based candidates can never be synthesized from a missing,
        # stale, unconfirmed or wrong-instrument candle.
        options=baseline+[
            {"strategy":x["strategy"],"side":x["side"],"evidence":x["evidence"]}
            for x in detections
            if x.get("strategy") in learner.ADVANCED and x.get("side") in ("LONG","SHORT")
        ]
        # Deduplicate arm labels without rewriting evidence.
        options=list({x["strategy"]:x for x in options}.values())
        confirmed_options = [item for item in options
                             if item["strategy"] in learner.ADVANCED]
        set_symbol_decision(symbol, "signal",
                            "CONFIRMED_SIGNAL" if confirmed_options else "VALID_NO_SIGNAL",
                            confirmed_arms=sorted(item["strategy"] for item in confirmed_options),
                            candidate_count=len(confirmed_options))
        if opportunity_audit is not None:
            if confirmed_options:
                opportunity_audit["slots_with_any_confirmed_signal"] += 1
            else:
                opportunity_audit["slots_with_no_confirmed_signal"] += 1
            for item in confirmed_options:
                entry_sampling.increment(opportunity_audit["confirmed_arm_opportunities"],
                                         item["strategy"])
        # The old 24h-only direction proxies dominated earlier losses despite
        # having no confirmed 15m setup. When we really checked OKX 15m for
        # this slot and found NO advanced candidate, keep a deterministic 20%
        # sentinel cohort so negative regimes remain observable. In all other
        # symbol slots, actual confirmed arms plus 20% CTRL are sampled.
        # Preserve legacy offline (advanced=None) and spot-proxy study tests.
        if advanced is not None and q["provider"] == "okx-swap" and not confirmed_options:
            if not entry_sampling.no_confirmed_baseline_probe(symbol, slot):
                if opportunity_audit is not None:
                    opportunity_audit["no_confirmed_signal_proxy_slots_skipped"] += 1
                set_symbol_decision(symbol, "sampling", "NO_SIGNAL_NOT_SAMPLED",
                                    reason="predeclared_20_percent_control_sampling")
                continue
            if opportunity_audit is not None:
                opportunity_audit["no_confirmed_signal_baseline_probes_allowed"] += 1
        # Rotate across pre-registered horizons when a symbol/arm/horizon is
        # already OPEN. This prevents artificial throughput loss from repeated
        # identical signatures; no future outcome participates in selection.
        chosen=allocation=None
        horizon_retry=0
        h=None
        for offset in range(len(horizons)):
            candidate_h=horizons[(slot+rank+offset)%len(horizons)]
            picked,mode=learner.choose(options, records, symbol, candidate_h, slot, rank+offset,
                                       profile=selection_profile)
            if picked is None:
                continue
            if ((symbol, q["provider"], picked["strategy"], candidate_h)
                    in existing_signatures):
                continue
            h=candidate_h
            chosen,allocation=picked,mode
            horizon_retry=offset
            break
        if chosen is None:
            set_symbol_decision(symbol, "selection", "NO_AVAILABLE_ARM_HORIZON",
                                reason="all_registered_arm_horizon_signatures_occupied")
            continue
        style,side=chosen["strategy"],chosen["side"]
        evidence={"price_change_24h_pct":round(q["pct24h"],6),
                  "quote_volume_24h":round(q["quote_volume_24h"],2),
                  "price_change_reference":q.get("price_change_reference","provider-24h-window"),
                  "signal_rule":"pre-registered confirmed-candle or 24h baseline",
                  "research_only":True,
                  "allocation_policy":"learner-v8-confirmed-quality-first-training-loss-guard",
                  "selection_mode":allocation,
                  "horizon_conflict_retries":horizon_retry,
                  "performance_neutral_allocation":(
                      allocation != "confirmed_signal_training_negative_downweighted"),
                  "training_loss_research_guard":(
                      "bounded_train_only_4to1_exploration_no_holdout_v1"
                      if allocation == "confirmed_signal_training_negative_downweighted"
                      else "inactive"),
                  "signal_catalog_version":"2026-10-19-band-sweep-research-v7",
                  "universe_version":universe.UNIVERSE_VERSION,
                  "sampling_stratum":list(universe.bucket(symbol, q["pct24h"], q["quote_volume_24h"])),
                  "sampling_rule":"sector-direction-volatility-roundrobin-15m",
                  "stratum_balance_policy":"seven_calendar_day_frozen_entry_counts_v2_no_outcomes",
                  "signal_slot_utc":stamp(dt.datetime.fromtimestamp(
                      slot*SIGNAL_SLOT_SECONDS, UTC)),
                  "independent_symbol_slot_policy":"one_open_per_symbol_per_15m_signal_slot_v1",
                  "eligible_horizons_at_selection":list(horizons),
                  "horizon_sampling_reason":"quality_first_cadence_bands_v1"}
        quality="exploratory; no tradable-edge claim"
        if chosen.get("evidence"):
            evidence.update(chosen["evidence"])
            quality="confirmed historical 15m OHLCV; still experimental"
        # A fresh same-venue quote is captured AFTER indicators are evaluated.
        # We never pretend the earlier screening ticker was an executable entry.
        try:
            entry = reobserve(symbol, q["provider"]) if reobserve else q
        except Exception as exc:
            if opportunity_audit is not None:
                opportunity_audit["fresh_entry_quote_rejections"] += 1
            set_symbol_decision(symbol, "entry_requote", "ENTRY_REQUOTE_FAILED",
                                reason=str(exc)[:120])
            continue
        if (entry["provider"], entry["market_type"], entry["instrument"]) != (
                q["provider"], q["market_type"], q["instrument"]):
            if opportunity_audit is not None:
                opportunity_audit["fresh_entry_quote_rejections"] += 1
            set_symbol_decision(symbol, "entry_requote", "ENTRY_QUOTE_MISMATCH",
                                reason="provider_market_type_or_instrument_changed")
            continue
        if (clock()-parse(entry["observed_at"])).total_seconds() > MAX_QUOTE_AGE_SECONDS:
            if opportunity_audit is not None:
                opportunity_audit["fresh_entry_quote_rejections"] += 1
            set_symbol_decision(symbol, "entry_requote", "ENTRY_QUOTE_STALE",
                                reason="fresh_entry_quote_age_exceeded")
            continue
        rid = "LAB-" + str(next_id + len(output))
        entered_at = max(moment, clock(), parse(entry["observed_at"]))
        rec = {"id": rid, "status": "OPEN", "created_at": stamp(entered_at),
               "entry_observed_at": entry["observed_at"], "entry_price": entry["price"],
               "evaluate_at": stamp(entered_at + dt.timedelta(hours=h)),
               "symbol": symbol, "instrument": entry["instrument"],
               "provider": entry["provider"], "market_type": entry["market_type"],
               "strategy": style, "side": side, "horizon_hours": h,
               "evidence": evidence,
               "cluster": "CRYPTO_BETA", "regime": "24h_down" if q["pct24h"] < 0 else "24h_up",
               "notional_usd": NOTIONAL_USD, "hypothetical_leverage": 3,
               "fee_per_side_pct": FEE_SIDE_PCT, "research_risk_pct": RESEARCH_RISK_PCT,
               "funding_assumption_usd": 0, "quality": quality,
               "friction_stress":friction.estimate_extra_round_trip_pct(
                    symbol,entry["pct24h"],entry["quote_volume_24h"],
                    entry.get("spread_pct_observed"))}
        validate_open(rec)
        output.append(rec)
        if opportunity_audit is not None:
            entry_sampling.increment(opportunity_audit["new_paper_opens_by_arm"], style)
        set_symbol_decision(symbol, "entry", "PAPER_OPEN_CREATED", strategy=style,
                            side=side, horizon_hours=h, record_id=rid)
        one_per_run.add(symbol)
    if opportunity_audit is not None and not output and quotes:
        opportunity_audit["no_new_entry_reason"] = (
            "ALL_AVAILABLE_SYMBOL_SLOTS_OCCUPIED_OR_CAPPED"
            if opportunity_audit["screened_symbol_slots"] == 0 else
            "NO_CONFIRMED_SIGNAL_AND_SPARSE_PROBES_GATED"
            if (opportunity_audit["slots_with_any_confirmed_signal"] == 0
                and opportunity_audit["no_confirmed_signal_proxy_slots_skipped"] > 0)
            else "NO_ELIGIBLE_FRESH_OPEN_AFTER_SELECTION")
    return output


def eligible_market_breadth(eligible):
    """Read-only, entry-frozen market regime/day breadth for eligible closes.

    Diversity diagnostics are not a statistical edge, and do not create
    missing days or assume trades from correlated crypto symbols are iid.
    """
    groups=defaultdict(lambda: {"n":0,"regimes":set(),"sectors":set(),
                                "dayparts":set(),"strata":set()})
    for r in eligible:
        entered=parse(r["created_at"])
        day=entered.date().isoformat()
        evidence=r.get("evidence") or {}
        sector=universe.ASSET_SECTORS.get(r.get("symbol"),"unknown")
        frozen=evidence.get("sampling_stratum")
        if isinstance(frozen,list) and len(frozen)==3:
            sector=str(frozen[0])
            label="/".join(str(part) for part in frozen)
        else:
            label="unknown_legacy"
        g=groups[day]
        g["n"]+=1
        g["regimes"].add(str(r.get("regime","unknown")))
        g["sectors"].add(sector)
        g["strata"].add(label)
        g["dayparts"].add(entered.hour//6)
    history=[{"utc_day":day,
              "eligible_closes":v["n"],
              "entry_regimes":sorted(v["regimes"]),
              "distinct_sectors":len(v["sectors"]),
              "distinct_frozen_strata":len(v["strata"]),
              "observed_utc_six_hour_bins":sorted(v["dayparts"])}
             for day,v in sorted(groups.items())]
    return {
        "policy":"entry_frozen_regime_sector_six_hour_bins_v1",
        "eligible_entry_days":len(groups),
        "distinct_sector_labels":len(set().union(
            *(g["sectors"] for g in groups.values())) if groups else set()),
        "days_with_both_up_and_down_regimes":sum(
            {"24h_up","24h_down"}.issubset(g["regimes"])
            for g in groups.values()),
        "days_with_all_four_utc_dayparts":sum(
            len(g["dayparts"])==4 for g in groups.values()),
        "recent_14_entry_days":history[-14:],
        "note":"Observed eligible entries only; no simulated missing dates or proof of independence.",
    }


def summarize(records, moment):
    closed = [r for r in records.values() if r["status"] == "CLOSED"]
    opened = [r for r in records.values() if r["status"] == "OPEN"]
    pending = sum(parse(r["evaluate_at"]) <= moment for r in opened)
    pnl = [r["net_pnl_usd"] for r in closed]
    gross_win = sum(p for p in pnl if p > 0)
    gross_loss = -sum(p for p in pnl if p < 0)
    by = defaultdict(list)
    for r in closed:
        by[r["strategy"] + " / " + str(r["horizon_hours"]) + "h"].append(r)
    eligible = [r for r in closed if not r.get("late_excluded") and
                r["market_type"] == "perpetual"]
    balance = peak = max_dd = 0.0
    for r in sorted(closed, key=lambda x: (x["resolved_at"], x["id"])):
        balance += r["net_pnl_usd"]
        peak = max(peak, balance)
        max_dd = max(max_dd, peak - balance)
    stress_rows=[r for r in closed if "stress_net_pnl_usd" in r]
    adaptive = learner.analysis(records, include_cells=True)
    sample = lambda arr: {
        "n": len(arr),
        "net_R": round(sum(r["normalized_R"] for r in arr), 5),
        "expectancy_R": round(sum(r["normalized_R"] for r in arr)/len(arr), 5) if arr else None
    }
    return {"schema_version": 8, "created": len(records), "closed": len(closed),
            "open": len(opened)-pending, "pending": pending,
            "wins": sum(p > 0 for p in pnl), "losses": sum(p < 0 for p in pnl),
            "win_rate": round(sum(p > 0 for p in pnl) / len(pnl), 4) if pnl else None,
            "net_pnl_usd": round(sum(pnl), 2),
            "economic_reconciliation": {
                "gross_before_fee_price_pnl_usd": round(
                    sum(r["net_pnl_usd"] + r["fee_round_trip_usd"] for r in closed), 2),
                "roundtrip_fee_usd": round(
                    sum(r["fee_round_trip_usd"] for r in closed), 2),
                "net_fee_only_pnl_usd": round(sum(pnl), 2),
                "fee_only_break_even_pct_per_entry": round(2 * FEE_SIDE_PCT, 4),
                "maker_fee_counterfactual": {
                    "modeled_closes": len(closed),
                    "assumed_maker_fee_pct_per_side": friction.MAKER_FEE_SIDE_PCT,
                    "break_even_round_trip_fee_pct": round(
                        2 * friction.MAKER_FEE_SIDE_PCT, 4),
                    "net_pnl_usd_same_outcomes": round(sum(
                        friction.maker_counterfactual(
                            r["signed_return_pct"], r["notional_usd"],
                            r["research_risk_pct"])["maker_net_pnl_usd"]
                        for r in closed), 2),
                    "net_R_same_outcomes": round(sum(
                        friction.maker_counterfactual(
                            r["signed_return_pct"], r["notional_usd"],
                            r["research_risk_pct"])["maker_normalized_R"]
                        for r in closed), 5),
                    "maker_fill_assumed_not_verified": True,
                    "note": (
                        "Illustrative counterfactual repricing of the same "
                        "fixed-horizon returns at 0.01% maker fee per side. "
                        "No maker fills, queue priority, adverse selection, "
                        "partial fills, spread capture, funding or impact are "
                        "verified; canonical PnL remains unchanged."),
                },
                "not_wallet_equity": True,
                "real_spread_funding_and_impact_unproven": True,
                "cumulative_drawdown_not_investable_account_drawdown": True,
            },
            "net_R": round(sum(r["normalized_R"] for r in closed), 5),
            "net_expectancy_R": sample(closed)["expectancy_R"],
            "profit_factor": round(gross_win/gross_loss, 4) if gross_loss else None,
            "max_closed_equity_drawdown_usd": round(max_dd, 2),
            "total_round_trip_fees_usd": round(sum(r["fee_round_trip_usd"] for r in closed), 2),
            "friction_stress_scenario": {
                "modeled_closes":len(stress_rows),
                "net_pnl_usd":round(sum(r["stress_net_pnl_usd"] for r in stress_rows),2),
                "net_R":round(sum(r["stress_normalized_R"] for r in stress_rows),5),
                "additional_assumed_cost_usd":round(
                    sum(r["stress_extra_cost_usd"] for r in stress_rows),2),
                "assumption":"entry bid-ask crossing plus hypothetical impact; not observed fills"},
            "universe_size":len(SYMBOLS),
            "universe_version":universe.UNIVERSE_VERSION,
            "capacity_policy":{
                "max_new_per_run":MAX_NEW_PER_RUN,
                "max_new_per_utc_day":MAX_NEW_PER_UTC_DAY,
                "max_open":MAX_OPEN,
                "max_open_per_symbol":MAX_PER_SYMBOL,
                "max_opens_per_symbol_per_15m_signal_slot":1},
            "late_closures": sum(r.get("late_excluded", False) for r in closed),
            "spot_proxy_closures": sum(r["market_type"] == "spot_proxy" for r in closed),
            "eligible_perpetual_timely": sample(eligible),
            "adaptive_research": adaptive,
            "cohort_diagnostics": cohort_diagnostics.summarize(records),
            "evidence_quality": {
                "eligible_timely_perpetual_closes":len(eligible),
                "eligible_share_of_all_closes":round(len(eligible)/len(closed),4) if closed else None,
                "distinct_utc_days":adaptive["eligible_days"],
                "market_breadth":eligible_market_breadth(eligible),
                "temporal_maturity":temporal_evidence.summarize(records, moment),
                "minimum_training_days":learner.MIN_TRAIN_DAYS,
                "training_day_coverage_ready":adaptive["eligible_days"]>=learner.MIN_TRAIN_DAYS,
                "validation_status":"NOT_PROVEN",
                "note":"Correlated trades/2-day trends do not prove edge; funding, slippage and margin not actual fills",
            },
            "fixed_horizon_outcomes": outcome_stats.summarize(records, moment),
            "strategy_horizon": {
                k: dict(sample(v), evidence="collect" if len(v) < 10 else
                        "hypothesis" if len(v) < 30 else "preliminary, correlated" if len(v) < 50
                        else "multi-regime validation needed")
                for k, v in sorted(by.items())},
            "limitations": [
                "Correlated trades are not independent evidence of edge",
                "Fixed-horizon only; NO stop-loss, take-profit or interim exit; delayed observations excluded from eligible sample",
                "Spot proxies excluded from eligible perpetual sample",
                "No actual order fills, variable funding, spread, slippage or liquidation",
                "Historical LAB-074..115 NOT imported; no verified robust edge"]}


def append_events(events, prev_seq, prev_hash, moment):
    if not events:
        return prev_seq, prev_hash
    EVENTS.mkdir(parents=True, exist_ok=True)
    # Legacy month files sort before this day's shard in lexicographic replay.
    # Monthly legacy 2026-10.jsonl => daily 2026-10_daily_08.jsonl.
    path = EVENTS / (moment.strftime("%Y-%m_daily_%d") + ".jsonl")
    seq, head = prev_seq, prev_hash
    with path.open("a", encoding="utf-8") as out:
        for kind, record in events:
            seq += 1
            obj = seal(seq, head, kind, record)
            out.write(canonical(obj) + "\n")
            head = obj["hash"]
        out.flush()
    return seq, head


def atomic_json(path, obj):
    import os, tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(obj, out, sort_keys=True, indent=2, allow_nan=False)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def run(requested=14, clock=utcnow, entry_mode="legacy-explore"):
    """Observe authentic market evidence; study many PAPER hypotheses by default.

    Research throughput and capital allocation are separate. Legacy-explore
    makes unfunded immutable counterfactual experiments; it NEVER authorizes
    an actual trading account or strategy promotion. Observe-only is available
    for maintenance, while authentic due exits ALWAYS remain active.
    """
    if entry_mode not in ("observe-only", "legacy-explore"):
        raise ValueError("invalid v8 entry_mode")
    if isinstance(requested, bool) or not isinstance(requested, int) or requested < 0:
        raise ValueError("invalid requested research entries")
    current = clock()
    records, seq, prev_hash, next_id = replay()
    previous = None
    if REPORT.exists():
        previous = json.loads(REPORT.read_text(encoding="utf-8"))
        if previous.get("schema_version") == 8:
            if previous.get("verified_events") != seq or previous.get("ledger_tip_sha256") != prev_hash:
                raise ValueError("INTEGRITY_FAILURE: persisted report disagrees with event chain")
    if any(int(r["id"][4:]) >= next_id for r in records.values()):
        raise ValueError("INTEGRITY_FAILURE ID counter")
    # A report timestamp is a persisted observation, not proof that a cron ran.
    # On recovery from a long gap, resolve overdue positions first and limit
    # creation of further likely-late observations; never synthesize exits.
    prior_gap_minutes = None
    if previous is not None and previous.get("schema_version") == 8:
        prior_gap_minutes = round((current - parse(previous["timestamp"])).total_seconds() / 60, 3)
        if prior_gap_minutes < -5:
            raise ValueError("CLOCK_INTEGRITY: previous report is in the future")
    recovery = (prior_gap_minutes is not None and
                prior_gap_minutes > SCHEDULE_DEGRADED_AFTER_MINUTES)
    coverage = recent_schedule_coverage(previous, prior_gap_minutes)
    requested_this_run, quality_reason = prospective_entry_budget(
        requested, coverage, recovery=recovery)
    allowed_horizons, horizon_reason = sampling_horizons(coverage)
    pre_safety_budget = requested_this_run
    # This cap is ONLY for manually requested OBSERVATION-ONLY maintenance;
    # the ordinary research scheduler actively samples high-volume PAPER
    # hypotheses. Evidence quality is enforced at candle/quote entry time and
    # at cohort validation, not by confusing losses with funded exposure.
    if entry_mode == "observe-only":
        requested_this_run = 0
        quality_reason = "unvalidated_legacy_v8_no_new_entries"
    cache, errors, blocked_providers = {}, {}, {}
    def read_quote(symbol, provider=None):
        providers = (provider,) if provider else PROVIDERS
        for name in providers:
            if name in blocked_providers:
                continue
            key = (symbol, name)
            if key not in cache:
                try:
                    cache[key] = quote(symbol, name, clock=clock)
                except urllib.error.HTTPError as exc:
                    cache[key] = None
                    errors[symbol + ":" + name] = "HTTP " + str(exc.code)
                    if exc.code in (401, 403, 451):
                        blocked_providers[name] = exc.code
                        errors["PROVIDER_BLOCKED:" + name] = "HTTP " + str(exc.code)
                except (urllib.error.URLError, TimeoutError, KeyError, TypeError,
                        ValueError, IndexError, RuntimeError, OSError) as exc:
                    cache[key] = None
                    errors[symbol + ":" + name] = str(exc)[:130]
            if cache[key] is not None:
                return cache[key]
        raise RuntimeError("DATA_UNAVAILABLE: no provider for " + symbol)
    closures, late, missing = close_due(records, read_quote, current, clock=clock)
    for r in closures:
        records[r["id"]] = r
    band_signal_gate_totals = {}
    def advanced(symbol, snapshot):
        try:
            current_band = {}
            found = signals.from_okx(symbol, snapshot, request_json, clock,
                                     diagnostics=current_band)
            for stage, passed in current_band.items():
                band_signal_gate_totals[stage] = (
                    band_signal_gate_totals.get(stage,0) + int(passed))
            return found
        except (urllib.error.URLError, TimeoutError, KeyError, TypeError,
                ValueError, IndexError, RuntimeError, OSError) as exc:
            errors["15m_OHLCV:" + symbol] = str(exc)[:150]
            return None
    def reobserve(symbol, provider):
        return quote(symbol, provider, clock=clock)
    entry_opportunity_audit = {}
    opens = new_candidates(records, read_quote, current, next_id, requested_this_run,
                           advanced=advanced, reobserve=reobserve, clock=clock,
                           horizons=allowed_horizons, opportunity_audit=entry_opportunity_audit)
    # Count ONLY successful confirmed OHLCV evaluations; a missing API
    # source does not silently count as zero market opportunities.
    entry_opportunity_audit["band_signal_gate_counts"] = dict(sorted(band_signal_gate_totals.items()))
    entry_opportunity_audit["entry_mode"] = entry_mode
    if entry_mode == "observe-only":
        entry_opportunity_audit["no_new_entry_reason"] = "UNVALIDATED_V8_EDGE_SAFETY_HOLD"
    for r in opens:
        records[r["id"]] = r
    events = [("CLOSE", r) for r in closures] + [("OPEN", r) for r in opens]
    # A no-signal/no-due tick previously called NO providers, then failed as
    # "all public market sources failed: {}". Independently sample a REAL
    # current public quote to attest the tick; this is NOT a simulated trade,
    # an invented fill or a backdated quote. Prefer the liquid majors, and
    # only when the regular OPEN/CLOSE workflow observed no valid quotes.
    observations = sum(x is not None for x in cache.values())
    heartbeat_attempted = []
    heartbeat = None
    if not observations:
        for symbol in ("BTC", "ETH", "SOL", "XRP"):
            heartbeat_attempted.append(symbol)
            try:
                heartbeat = read_quote(symbol)
                break
            except RuntimeError:
                # Expected per-symbol provider exhaustion. The source error
                # record retains all real venue response failures.
                continue
        observations = sum(x is not None for x in cache.values())
    if not observations:
        raise RuntimeError("DATA_UNAVAILABLE: all public market sources failed; "
                           "heartbeat symbols attempted=" +
                           ",".join(heartbeat_attempted) + "; errors=" +
                           json.dumps(errors, sort_keys=True)[:1000])
    # In CI/GitHub Actions, ledger + summary are committed together as one Git commit.
    seq, prev_hash = append_events(events, seq, prev_hash, current)
    # Replay *after* writing ensures hash-chain + individual records are consistent.
    confirmed, seq2, head2, _ = replay()
    if seq != seq2 or prev_hash != head2 or confirmed != records:
        raise ValueError("INTEGRITY_FAILURE: event replay mismatch")
    result = summarize(records, current)
    result.update(status=("OBSERVE_ONLY_NO_NEW_V8_ENTRIES" if entry_mode == "observe-only"
                          else "OK" if opens else "NO_NEW_SIGNALS"),
                  entry_mode=entry_mode,
                  entry_safety_policy={
                      "policy": "high-throughput-paper-research-no-promotion-v2",
                      "new_entries_permitted": entry_mode == "legacy-explore",
                      "prospective_entry_budget_before_safety_hold": pre_safety_budget,
                      "new_entries_after_safety_hold": requested_this_run,
                      "due_exits_still_processed": True,
                      "research_only": True,
                      "no_live_trades_or_orders": True,
                      "manual_observation_only_mode": "observe-only",
                      "requires_new_independent_after_cost_evidence_for_promotion": True,
                      "not_a_funded_portfolio": True,
                  },
                  timestamp=stamp(current), added=len(opens), closed_this_run=len(closures),
                  late_closed_this_run=late, missed_due_snapshots=missing,
                  provider_observations=observations, source_errors=errors,
                  entry_opportunity_audit=entry_opportunity_audit,
                  live_source_quality={
                      "validated_real_public_quotes": observations,
                      "validated_perpetual_quotes": sum(
                          q is not None and q["market_type"]=="perpetual"
                          for q in cache.values()),
                      "validated_spot_proxy_quotes": sum(
                          q is not None and q["market_type"]=="spot_proxy"
                          for q in cache.values()),
                      "successful_sources": sorted({
                          provider for (_,provider),q in cache.items()
                          if q is not None}),
                      "unavailable_symbol_source_requests": sum(
                          q is None for q in cache.values()),
                      "real_perpetual_quote_available_this_tick": any(
                          q is not None and q["market_type"]=="perpetual"
                          for q in cache.values()),
                      "note": "Fresh validated public snapshots only. Spot proxies do not count toward perpetual strategy evidence.",
                  },
                  observation_heartbeat={
                      "attempted_symbols": heartbeat_attempted,
                      "attested_by_real_quote": heartbeat is not None,
                      "provider": heartbeat["provider"] if heartbeat else None,
                      "instrument": heartbeat["instrument"] if heartbeat else None,
                      "observed_at": heartbeat["observed_at"] if heartbeat else None,
                      "note": "Only a validated actual-time public quote can attest idle ticks; never fabricates an OPEN/CLOSE.",
                  },
                  blocked_market_providers=blocked_providers,
                  scheduling_diagnostics={
                      **coverage,
                      "prior_observation_gap_minutes": prior_gap_minutes,
                      "degraded_after_minutes": SCHEDULE_DEGRADED_AFTER_MINUTES,
                      "recovery_throttled": recovery,
                      "requested_new_this_run": requested_this_run,
                      "normal_requested_new": requested,
                      "entry_sampling_quality_gate": quality_reason,
                      "allowed_new_entry_horizons_hours": list(allowed_horizons),
                      "horizon_sampling_quality_gate": horizon_reason,
                      "throttle_applies_to": "new OPEN only; existing due exits still attempted",
                      "note": "GitHub Actions cron is best-effort; late exits remain excluded from evidence",
                  },
                  verified_events=seq, ledger_tip_sha256=prev_hash,
                  workflow_interval_note="GitHub scheduled triggers are best-effort")
    result["opportunity_history"] = opportunity_history.append(
        BASE / "data" / "opportunity_history.jsonl", timestamp=stamp(current), entry_mode=entry_mode,
        audit=entry_opportunity_audit, added=len(opens), status=result["status"],
        verified_events=seq)
    active = [r for r in records.values() if r["status"] == "OPEN"]
    recent_closed = sorted((r for r in records.values() if r["status"] == "CLOSED"),
                           key=lambda r: (r["resolved_at"], r["id"]), reverse=True)[:80]
    recent = sorted(active, key=lambda r: (r["created_at"], r["id"]), reverse=True) + recent_closed
    atomic_json(STATE, {"schema_version": 8, "timestamp": stamp(current),
                        "records": recent, "ledger_tip_sha256": prev_hash,
                        "all_events_verified": seq})
    atomic_json(REPORT, result)
    print(json.dumps(result, indent=2, sort_keys=True))
    return result


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Strict prospective paper research")
    ap.add_argument("--count", type=int, default=14)
    ap.add_argument(
        "--entry-mode", choices=("observe-only", "legacy-explore"),
        default="legacy-explore",
        help="Default legacy-explore samples many strictly PAPER hypotheses, "
             "keeps matched cost/provenance diagnostics and never sends orders. "
             "Use observe-only explicitly to capture quotes and close positions "
             "without opening more hypothetical research entries.")
    ap.add_argument("--verify-only", action="store_true")
    args = ap.parse_args()
    if args.verify_only:
        rs, seq, head, nxt = replay()
        print(json.dumps({"verified": True, "events": seq,
                          "records": len(rs), "next_id": nxt, "hash": head}))
    else:
        run(args.count, entry_mode=args.entry_mode)
