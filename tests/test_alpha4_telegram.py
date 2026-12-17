"""Alpha4 Telegram bot isolation (ALPHA4-E001).

Locks:
  * tg_bot_alpha4 reads dry_data/alpha4_state.json, writes ONLY
    dry_data/alpha4_cmd.json (never state) — mirrors the Alpha3 read-only
    safety contract (test_alpha3_telegram.py).
  * Own bot identity: ALPHA4_* token env, own single-instance mutex.
  * No runner imports (mutex would kill the bot when a runner is live).
  * No Alpha3 token/chat references.
Side effects isolated (no Telegram sends in tests).
"""
import os
import sys

sys.path.insert(0, str(__import__('pathlib').Path(__file__).resolve().parent.parent))

import tg_bot_alpha4 as bot


class TestIdentity:
    def test_state_and_cmd_are_alpha4(self):
        assert str(bot.STATE_FILE).endswith('alpha4_state.json')
        assert str(bot.CMD_FILE).endswith('alpha4_cmd.json')
        assert 'alpha3' not in str(bot.STATE_FILE)
        assert 'alpha3' not in str(bot.CMD_FILE)

    def test_own_token_env(self):
        import inspect
        src = inspect.getsource(bot)
        assert 'ALPHA4_TELEGRAM_BOT_TOKEN' in src
        assert 'ALPHA4_TELEGRAM_CHAT_ID' in src

    def test_no_alpha3_token_fallback(self):
        import inspect
        src = inspect.getsource(bot)
        assert 'ALPHA2_TELEGRAM_BOT_TOKEN' not in src
        assert 'ALPHA2_TELEGRAM_CHAT_ID' not in src

    def test_no_runner_imports(self):
        import inspect
        import re
        src = inspect.getsource(bot)
        stmts = re.findall(r"^\s*(?:from|import)\s+alpha[34]_dry_runner.*$",
                           src, flags=re.MULTILINE)
        assert stmts == [], f"runner import statements found: {stmts}"

    def test_own_mutex(self):
        import inspect
        src = inspect.getsource(bot)
        assert "'alpha4_telegram_bot'" in src
        assert "'alpha3_telegram_bot'" not in src

    def test_missing_token_exits_nonzero(self, monkeypatch, capsys):
        monkeypatch.setattr(bot, 'TOKEN', '')
        try:
            bot.main()
        except SystemExit as e:
            assert e.code != 0
        else:
            raise AssertionError("main() must exit when TOKEN is empty")


class TestNotifyChannel:
    def test_alpha4_channel_resolves_own_creds(self, monkeypatch):
        import notify as N
        monkeypatch.setattr(N, '_alpha4_token', 'TOK')
        monkeypatch.setattr(N, '_alpha4_chat_id', 'CHAT')
        monkeypatch.setattr(N, '_load_env', lambda: None)
        assert N._resolve('alpha4') == ('TOK', 'CHAT')

    def test_alpha4_channel_no_leak_to_alpha3(self, monkeypatch):
        import notify as N
        monkeypatch.setattr(N, '_alpha4_token', '')
        monkeypatch.setattr(N, '_alpha4_chat_id', '')
        monkeypatch.setattr(N, '_alpha2_token', 'A3TOK')
        monkeypatch.setattr(N, '_alpha2_chat_id', 'A3CHAT')
        monkeypatch.setattr(N, '_load_env', lambda: None)
        assert N.send_message("hi", bot='alpha4') is False

    def test_runner_uses_alpha4_channel(self):
        import inspect
        import alpha4_dry_runner as R4
        src = inspect.getsource(R4)
        assert "bot='alpha2'" not in src
        assert "bot='alpha4'" in src
