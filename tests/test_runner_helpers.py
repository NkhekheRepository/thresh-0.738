"""Runner helper sanity: state schema + feature array conversion."""
import numpy as np
import alpha3_dry_runner as R


def test_default_state_schema():
    s = R.default_state()
    for key in ('capital', 'equity', 'effective_equity', 'open_positions',
                'trades', 'total_trades', 'total_wins', 'total_losses',
                'cooldown_remaining', 'stake_pct', 'leverage'):
        assert key in s


def test_model_array_shape():
    _, _, train_order = R.load_meta_labeler()
    feat = {f: 1.0 for f in R.FEATURE_ORDER}
    arr = R.features_to_model_array(feat, train_order)
    assert arr is not None and arr.shape == (1, 36)
    assert arr.dtype == np.float32


def test_model_array_none():
    assert R.features_to_model_array(None, None) is None
