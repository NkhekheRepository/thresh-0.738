"""Shared rule-based regime classifier (unify Phase 3 / proof ladder).

BULL/BEAR/SIDEWAYS/VOLATILE/TRANSITION/UNKNOWN with confidence, from past
closes only (point-in-time safe). Ported verbatim from alpha4_dry_runner
(ALPHA4-E001..E009 oracle); thresholds are empirical constants re-estimated
by scripts/calibrate_regime.py over labeled_features.csv (n=3.3M), NOT magic:

  - DRIFT_TREND=0.0003  <- P70 cut of |ret_50| (~0.0143/50 bars) maximising
    directional-vs-sideways persistence separation (0.29).
  - VOL_HIGH=0.01       <- kept at the vol knee where P(forward vol stays in
    the fat tail) crosses ~0.5 (0.49 at vol_50~0.01, 0.71 at 0.0143+).
  - Confidence = empirical P(persistence): BULL/BEAR follow the measured
    log-drift curve 0.50+0.146*log10(1000*|drift|) with empirical ceiling
    0.75 (top drift bucket: 0.752). The old 0.50+|drift|*500 saturated every
    live bot at 0.9; that is not supported by the data.
Regimes gate REPORTING, never edge beliefs or entries.
"""
import math
import statistics as _st

BULL, BEAR, SIDEWAYS, VOLATILE, TRANSITION, UNKNOWN = (
    'BULL', 'BEAR', 'SIDEWAYS', 'VOLATILE', 'TRANSITION', 'UNKNOWN')

MIN_BARS = 30
DRIFT_TREND = 0.0003
VOL_HIGH = 0.01
BASE_CONF = 0.50
MAX_DIR_CONF = 0.75       # empirical ceiling: P(persistence) at |ret_50| ~ 0.05
MAX_VOL_CONF = 0.65       # empirical vol-persistence curve cap
SIDEWAYS_CONF = 0.52      # no-drift persistence base (~coin flip; honest low edge)
TRANSITION_CONF = 0.55    # flip alert semantics (deliberately modest)
DRIFT_SLOPE = 0.146       # d(persistence)/d(log10(|drift|)) from the fit
VOL_SLOPE = 0.15          # d(conf)/d(log10(vol/0.0016)) from the vol table
VOL_REF = 0.0016          # vol below which P(high vol ahead) ~ 0 (0.005)


def _dir_conf(drift):
    """Empirical P(forward sign matches trailing drift), log-drift fit."""
    try:
        return min(MAX_DIR_CONF, BASE_CONF + DRIFT_SLOPE * math.log10(1000 * abs(drift)))
    except (ValueError, OverflowError):
        return BASE_CONF


def _vol_conf(vol):
    """Empirical P(forward vol stays in the top tail), log-vol fit."""
    try:
        return min(MAX_VOL_CONF, 0.5 + VOL_SLOPE * math.log10(max(vol, VOL_REF) / VOL_REF))
    except (ValueError, OverflowError):
        return BASE_CONF


def classify(closes):
    """Pure function: closes -> (regime, confidence). Never raises."""
    try:
        closes = [float(c) for c in (closes or [])]
        if len(closes) < MIN_BARS:
            return UNKNOWN, 0.0
        rets = [(closes[i] - closes[i - 1]) / closes[i - 1]
                for i in range(1, len(closes)) if closes[i - 1]]
        if not rets:
            return UNKNOWN, 0.0
        drift = sum(rets) / len(rets)
        vol = _st.pstdev(rets) if len(rets) > 1 else 0.0
        if vol > VOL_HIGH and abs(drift) < vol / 2:
            regime, conf = (VOLATILE, _vol_conf(vol))
        elif drift > DRIFT_TREND:
            regime, conf = (BULL, _dir_conf(drift))
        elif drift < -DRIFT_TREND:
            regime, conf = ('BEAR', _dir_conf(drift))
        else:
            regime, conf = (SIDEWAYS, SIDEWAYS_CONF)
        half = rets[len(rets) // 2:]
        hdrift = sum(half) / len(half) if half else 0.0
        if regime in (BULL, BEAR) and hdrift * drift < 0:
            regime, conf = (TRANSITION, TRANSITION_CONF)
        return regime, round(conf, 3)
    except Exception:
        return UNKNOWN, 0.0


def record(state, closes=None):
    """Stateful wrapper: persists regime + confidence on state dict.

    2026-12-16 audit fix: previously state price_history across every symbol
    was flattened into one closes list. Pooling closes from BTC (~90k) and a
    sub-dollar alt creates absurd cross-symbol returns, pinning vol above
    VOL_HIGH and drift near zero, so the ledger recorded VOLATILE on 3,336 of
    3,336 trades. Classify each symbol's own series and take the
    confidence-weighted majority instead. Still observational only.
    """
    try:
        if closes is None:
            votes = {}
            for ph in (state.get('price_history', {}) or {}).values():
                if len(ph) >= MIN_BARS:
                    reg, conf = classify([c['close'] for c in ph[-60:]])
                    if reg != UNKNOWN:
                        cnt, csum = votes.get(reg, (0, 0.0))
                        votes[reg] = (cnt + 1, csum + conf)
            if not votes:
                regime, conf = UNKNOWN, 0.0
            else:
                regime = max(votes, key=lambda r: (votes[r][1], votes[r][0]))
                cnt, csum = votes[regime]
                conf = round(csum / cnt, 3)
        else:
            regime, conf = classify(closes)
        state['regime'] = regime
        state['regime_confidence'] = conf
        return regime, conf
    except Exception:
        state['regime'] = UNKNOWN
        state['regime_confidence'] = 0.0
        return UNKNOWN, 0.0
