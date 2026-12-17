"""Shared pricefeed: tape I/O, payload validation, last-good merge.
No network (stub sessions). Side-effect free (tmp dirs via monkeypatch).
"""
import json
import time

import pricefeed as PF


class _Resp:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload

    def json(self):
        return self._payload


class _Sess:
    def __init__(self, klines, book=None):
        self._klines = klines
        self._book = book

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url, params=None, timeout=None):
        if 'klines' in url:
            return _Resp(200, self._klines)
        return _Resp(200, self._book)


def _kline(o='100.0', c='101.0', v='12.5', ct=1700000059999):
    return [1700000000000, o, '102.0', '99.0', c, v, ct,
            'x', 1, 'y', 'z', 'w']


def test_fetch_symbol_ok():
    sess = _Sess([_kline()], {'bidPrice': '100.9', 'askPrice': '101.1',
                              'bidQty': '5', 'askQty': '6'})
    sym, out = PF.fetch_symbol('TSTUSDT', sess, need_book=True)
    assert sym == 'TSTUSDT'
    assert out['ohlcv']['close'] == 101.0
    assert out['book']['bid'] == 100.9
    assert out['error'] is None


def test_fetch_symbol_error_dict():
    sess = _Sess({"code": -1121, "msg": "Invalid symbol."})
    _, out = PF.fetch_symbol('NOPEUSDT', sess, need_book=False)
    assert out['ohlcv'] is None
    assert out['error'] is not None


def test_fetch_symbol_http_error():
    class Bad:
        def get(self, *a, **k):
            return _Resp(400, {})
    _, out = PF.fetch_symbol('X', Bad(), need_book=False)
    assert out['ohlcv'] is None and 'HTTP 400' in out['error']


def test_tape_roundtrip_and_age(tmp_path, monkeypatch):
    monkeypatch.setattr(PF, 'TAPE_DIR', tmp_path)
    PF.atomic_write(tmp_path / 'A.json', {'ohlcv': {'close': 1.0},
                                          'book': None, 'ts': time.time() - 5})
    snap = PF.load_tape('A')
    assert snap['ohlcv']['close'] == 1.0
    age = PF.tape_age('A')
    assert 4.0 < age < 30.0
    assert PF.load_tape('MISSING') is None
    assert PF.tape_age('MISSING') is None


def test_run_cycle_merges_last_good(tmp_path, monkeypatch):
    monkeypatch.setattr(PF, 'TAPE_DIR', tmp_path)
    good = {'ohlcv': {'close': 9.0}, 'book': {'bid': 8.9},
            'ts': time.time(), 'error': None}
    PF.atomic_write(tmp_path / 'TSTUSDT.json', good)
    sess = _Sess({"code": -1121, "msg": "x"})  # failing fetch now
    monkeypatch.setattr(PF, 'fetch_symbol',
                        lambda s, session=None, need_book=True: (s, {
                            'ohlcv': None, 'book': None,
                            'ts': time.time(), 'error': 'HTTP 400'}))
    import requests as rq
    monkeypatch.setattr(rq, 'Session', lambda: sess)
    stats = PF.run_cycle(['TSTUSDT'], set())
    assert stats['fetch_err'] == 1 and stats['ok'] == 1  # merged = servable
    snap = PF.load_tape('TSTUSDT')
    assert snap['ohlcv']['close'] == 9.0  # last good kept
