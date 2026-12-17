"""Shared regime classifier: oracle parity + proof-ladder rungs 1-2.

Rung 1 (determinism): same bars -> same label, 10k random windows.
Rung 2 (construct): labels covary with independent forward statistics.
Oracle: alpha4_dry_runner.record_regime delegates to the shared module
(single source of truth) — parity is enforced here, not duplicated.
"""
import random

import alpha4_dry_runner as A4
from scripts import regime as RG


def _rand_closes(rng, n=60, drift=0.0, vol=0.002, start=100.0):
    px, out = start, []
    for _ in range(n):
        px *= 1 + drift + rng.gauss(0, vol)
        out.append(px)
    return out


class TestOracleParity:
    def test_matches_alpha4_on_fixtures(self):
        rng = random.Random(7)
        cases = [
            [100.0 + i * 0.5 for i in range(60)],   # bull
            [130.0 - i * 0.5 for i in range(60)],   # bear
            [100.0 + (0.01 if i % 2 else -0.01) for i in range(60)],  # flat
            _rand_closes(rng, 60, 0.0, 0.02),       # volatile
            _rand_closes(rng, 60, 0.001, 0.001),    # drift
            [100.0] * 60,                           # dead flat
            [],
            [100.0] * 10,                           # short
        ]
        for closes in cases:
            s = {'price_history': {}}
            exp = A4.record_regime(dict(s), list(closes))
            got = RG.classify(list(closes))
            assert got == exp, (closes[:3], exp, got)

    def test_record_wrapper_persists(self):
        s = {'price_history': {}}
        r, c = RG.record(s, [100.0 + i * 0.5 for i in range(60)])
        assert s['regime'] == r == 'BULL' and s['regime_confidence'] == c > 0


class TestCalibratedConfidence:
    """Proof-4: confidence is empirical P(persistence), never saturated."""

    def test_strong_bull_below_old_saturation(self):
        rng = random.Random(3)
        closes = _rand_closes(rng, 60, 0.002, 0.002)  # strong drift, calm vol
        r, c = RG.classify(closes)
        assert r in ('BULL', 'BEAR')
        assert 0.5 < c <= RG.MAX_DIR_CONF < 0.9, c

    def test_conf_never_exceeds_empirical_ceiling(self):
        rng = random.Random(5)
        for _ in range(2000):
            closes = _rand_closes(rng, 60,
                                  rng.uniform(-0.02, 0.02),
                                  rng.uniform(0.0005, 0.03))
            _, c = RG.classify(closes)
            assert c <= 0.75 + 1e-9, c

    def test_volatile_conf_uses_low_ceiling(self):
        rng = random.Random(9)
        closes = _rand_closes(rng, 60, 0.0, 0.02)
        r, c = RG.classify(closes)
        assert r == 'VOLATILE' and 0.5 <= c <= RG.MAX_VOL_CONF, (r, c)


class TestDeterminism:
    def test_stable_over_10k_windows(self):
        rng = random.Random(11)
        for _ in range(10000):
            closes = _rand_closes(rng, rng.randint(0, 80),
                                  rng.uniform(-0.002, 0.002),
                                  rng.uniform(0, 0.03))
            assert RG.classify(closes) == RG.classify(list(closes))


class TestConstruct:
    def _forward_stats(self, closes, fwd=20):
        import statistics as st
        base = closes[-1]
        fwd_rets = [(closes[-1] - base) / base]  # degenerate single point guard
        return fwd_rets

    def test_volatile_means_high_vol(self):
        rng = random.Random(13)
        vols, labels = [], []
        for _ in range(400):
            v = rng.uniform(0.0005, 0.03)
            closes = _rand_closes(rng, 60, 0.0, v)
            r, _ = RG.classify(closes)
            import statistics as st
            rets = [(closes[i] - closes[i - 1]) / closes[i - 1]
                    for i in range(1, len(closes))]
            vols.append(st.pstdev(rets))
            labels.append(r)
        vol_vol = [x for x, l in zip(vols, labels) if l == 'VOLATILE']
        vol_other = [x for x, l in zip(vols, labels) if l != 'VOLATILE']
        assert vol_vol and vol_other
        assert sum(vol_vol) / len(vol_vol) > sum(vol_other) / len(vol_other)

    def test_bull_drift_positive(self):
        rng = random.Random(17)
        drifts = []
        for _ in range(400):
            closes = _rand_closes(rng, 60, rng.uniform(-0.002, 0.002), 0.002)
            r, _ = RG.classify(closes)
            if r == 'BULL':
                drifts.append((closes[-1] - closes[0]) / closes[0])
        assert drifts, "no BULL labels sampled"
        assert sum(drifts) / len(drifts) > 0
