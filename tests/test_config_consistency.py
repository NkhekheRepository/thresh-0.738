"""Config consistency: runner constants MUST match meta-labeler training config.

This guards the Wave 6 lesson: 'registration config field names are part of the
contract' — a silent mismatch between the live runner and the trained model's
feature/labels would make the meta-labeler meaningless.

K=60 H=100 TP3%/SL1.5% retrain landed (2026-09-07). Runner and model artifact
now both use K=60, H=100, TP=3%, SL=1.5%, FEE=0.05%, 33-symbol universe
(10-asset base + majors/mids expansion 2026-09-11; model sha 1091b967,
threshold 0.59 (user decision 2026-09-13), OOF AUC 0.572 on 854k samples (48 assets)).
"""
import joblib

import alpha3_dry_runner as R
from scripts import meta_labeler_config as MC
from binance_config import ALPHA3_ASSETS


def test_k_horizon_match():
    # K reflects the alpha3 LIVE runner contract.
    assert R.K == MC.K == 60
    assert R.H == MC.H == 100
    assert R.INTERVAL == 10  # 10s polls (runner) vs MC.INTERVAL_SEC=60 (meta-labeler 60s bars) — intentionally different
    assert MC.INTERVAL_SEC == 60


def test_model_artifact_train_config_and_known_skews():
    # (Historical name was test_model_artifact_k_is_40 from the K40 era.)
    # K60 H100 TP3/SL1.5 retrain landed (2026-09-07). Strict pins where the
    # artifact MUST match; explicit locks where it is KNOWN-skewed (retrain or
    # re-stamp is separate validation — never silent here). Surfaced read-only
    # in GET /integrity.
    model_data = joblib.load(R.META_LABELER_PATH)
    assert model_data["config"]["K"] == 60
    assert model_data["config"]["H"] == MC.H
    assert model_data["config"]["SL_PCT"] == MC.SL_PCT == -0.015
    assert model_data["config"]["FEE_RATE"] == MC.FEE_RATE == 0.0005
    # KNOWN SKEW 1: artifact threshold is the training F1-optimum (0.5);
    # the live gate is the runner constant (0.59) + tune-file override.
    assert model_data["threshold"] == 0.5
    # KNOWN SKEW 2: artifact labels were trained at TP 1% while runners
    # resolve TP 3% (ADR-0004 live observation, unchanged).
    assert model_data["config"]["TP_PCT"] == 0.01


def test_tp_sl_fee_match():
    # TP 3.0% fleet standard (runner-authoritative). Training config + labels
    # at TP 3%; production artifact trained at TP 1% (skew locked above).
    # E-TP2 (user decision 2026-09-24): the 2.0% risk-adjusted alternative was
    # evaluated and not adopted; fleet barrier remains TP 3.0%.
    assert R.WIN_PCT == 0.03
    assert MC.TP_PCT == 0.03
    assert R.LOSS_PCT == MC.SL_PCT == -0.015
    assert R.FEE_RATE == MC.FEE_RATE == 0.0005


def test_asset_universe_match():
    # Known drift (2026-09-22): live universe expanded 33 -> 54 -> 70 while
    # the model artifact stays on its 54-holding set. Locked as-is.
    assert len(ALPHA3_ASSETS) == 70
    assert len(MC.HOLDINGS) == 54
    assert set(MC.HOLDINGS) <= set(ALPHA3_ASSETS)


def test_threshold_default_matches():
    # Live gate 0.59 (user decision 2026-09-13): runner constant + tune-file
    # override (ALPHAO-E001). Artifact threshold is informational fallback
    # only (training optimum 0.5; skew locked in the artifact test above).
    model_data = joblib.load(R.META_LABELER_PATH)
    assert model_data["threshold"] == 0.5
    assert R.META_THRESHOLD == 0.59
    assert MC.PROB_THRESHOLD_DEFAULT == 0.59
