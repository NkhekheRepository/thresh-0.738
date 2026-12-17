FROM python:3.12-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
  && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY . .

# dry_data is runtime state — keep it as a volume, not baked into the image
VOLUME ["/app/dry_data"]

# Runner defaults: paper-only (no order placement), public price feed.
# Override at runtime via .env / compose environment.
ENV BINANCE_USE_TESTNET=false \
    BINANCE_DEMO_LIVE=false \
    TRADING_MODE=testnet

CMD ["python", "alpha3_dry_runner.py", "--stake", "0.20", "--leverage", "20"]
