$env:BINANCE_DEMO_LIVE='false'
$env:BINANCE_USE_LIVE='true'
$env:BINANCE_USE_TESTNET='false'
$env:TRADING_MODE='testnet'
& "C:\Users\Nkhekhe\alpha_system\.venv\Scripts\python.exe" -m pytest --ignore=tests/test_alpha3_model_consistency.py -p no:warnings --tb=short -q