"""Verified Bybit market lifecycle for any trading bot.

The Bybit adapter knows how to send and read one request at a time. This
module knows what a correct trade lifecycle looks like:

* prove the account and one-way position mode before spending anything;
* place only isolated, uniquely identified market orders;
* verify fills and flat state by rereading Bybit instead of trusting an order
  acknowledgement;
* preserve a catastrophic exchange-side stop without changing a runner's
  primary TP/SL poll behavior;
* never infer a balance, position, fill, or transfer from a failed read.

Every order carries an explicit bot-scoped ``orderLinkId`` so multiple bots
can share one Bybit credential while remaining attributable in Bybit's own
order and execution records. It has no Binance imports and takes an adapter
object, so unit tests can use a fake venue without network access.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from scripts.exchanges.base import (
    ExecutionOutcome,
    OrderFill,
    OrderResult,
    VenueError,
    VenueOrderError,
    VenueReadError,
)


@dataclass(frozen=True)
class VerifiedFill:
    order_id: str
    order_link_id: str
    symbol: str
    side: str
    qty: float
    vwap: float
    fee: float
    fee_currency: str
    maker: bool
    status: str
    position_flat: Optional[bool] = None


@dataclass(frozen=True)
class CatastrophicStop:
    symbol: str
    stop_loss: float
    skipped: bool = False
    warning: Optional[str] = None


@dataclass(frozen=True)
class SizedOrder:
    symbol: str
    direction: str
    qty: float
    notional: float
    execution_price: float
    leverage: float


def _signed_abs(value: Any) -> float:
    try:
        return abs(float(value))
    except (TypeError, ValueError):
        return 0.0


def make_link_id(prefix: str, suffix_length: int = 16) -> str:
    """Make a bot-scoped Bybit order-link ID.

    Bybit allows 36 ASCII letters/digits/dash/underscore characters. The
    prefix identifies the bot on a shared credential; the random suffix keeps
    every order unique.
    """
    prefix = str(prefix or "").strip()
    if not prefix or len(prefix) > 18:
        raise VenueOrderError(
            f"invalid order-link prefix {prefix!r}",
            reason="order_link_invalid")
    if any(ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
           for ch in prefix):
        raise VenueOrderError(
            f"invalid order-link prefix {prefix!r}",
            reason="order_link_invalid")
    token = f"{prefix}-{uuid.uuid4().hex[:max(1, suffix_length)]}"
    return token[:36]


def summarize_fills(fills: List[OrderFill], fee_currency: str = "USDT") -> Dict[str, Any]:
    """Aggregate fills into one verifiable execution record.

    Every fill must have a nonzero quantity and a known fee currency. Funding,
    ADL, delivery, and settlement rows are already excluded by the adapter, but
    this layer refuses to account for a fill whose fee currency is missing or
    unexpected because that would corrupt realized PnL.
    """
    if not fills:
        raise VenueOrderError("no fills available for verification",
                             reason="fill_unconfirmed")
    total_qty = sum(_signed_abs(fill.qty) for fill in fills)
    if total_qty <= 0:
        raise VenueOrderError("fills sum to zero quantity",
                             reason="fill_unconfirmed")
    gross = sum(_signed_abs(fill.qty) * float(fill.price or 0.0)
                for fill in fills)
    fee = sum(float(fill.fee or 0.0) for fill in fills)
    currencies = {str(fill.fee_currency or "") for fill in fills}
    if currencies != {fee_currency}:
        raise VenueOrderError(
            f"unexpected fill fee currencies {sorted(currencies)}; expected "
            f"{fee_currency}", reason="fee_currency_mismatch")
    return {
        "qty": total_qty,
        "vwap": gross / total_qty,
        "fee": fee,
        "fee_currency": fee_currency,
        "maker": all(bool(fill.maker) for fill in fills),
        "exec_ids": [fill.order_id for fill in fills],
    }


def order_fill_complete(status_side: Optional[str], filled_qty: float,
                        leaves_qty: float, expected_qty: float) -> bool:
    """True only when Bybit reports enough executed quantity.

    Absolute order status strings vary (`Filled`, `PartiallyFilled`, etc.), so
    quantities—not status text—are authoritative. A small relative tolerance
    accommodates Decimal/float conversion without permitting a partial fill to
    pass as complete.
    """
    _ = status_side
    expected = _signed_abs(expected_qty)
    if expected <= 0:
        return False
    tolerance = max(1e-9, expected * 1e-6)
    return filled_qty + tolerance >= expected and leaves_qty <= tolerance


def verify_market_fill(adapter: Any, result: OrderResult, expected_qty: float,
                       *, timeout: float = 10.0, poll: float = 0.25,
                       clock: Callable[[], float] = time.monotonic,
                       sleeper: Callable[[float], None] = time.sleep,
                       fee_currency: str = "USDT") -> VerifiedFill:
    """Confirm a market order by rereading Bybit until it is provably filled.

    An order acknowledgement is not a fill. This polls order status and the
    order's executions for a bounded time, then verifies the position state
    separately if the caller needs flat confirmation. Timeouts raise instead
    of returning a provisional fill.
    """
    deadline = clock() + max(0.0, timeout)
    last_status = ""
    while True:
        fills = adapter.get_order_fills(order_id=result.order_id,
                                        order_link_id=result.order_link_id)
        summary = None
        try:
            summary = summarize_fills(fills, fee_currency=fee_currency)
        except VenueOrderError:
            summary = None
        status = adapter.get_order_status(order_id=result.order_id,
                                          order_link_id=result.order_link_id)
        status_side = status.side if status is not None else None
        filled_qty = (status.filled_qty if status is not None
                      else (summary["qty"] if summary else 0.0))
        leaves_qty = status.leaves_qty if status is not None else 0.0
        last_status = status.status if status is not None else last_status
        if summary is not None and order_fill_complete(
                status_side, filled_qty, leaves_qty, expected_qty):
            return VerifiedFill(
                order_id=result.order_id,
                order_link_id=result.order_link_id,
                symbol=result.symbol,
                side=result.side,
                qty=summary["qty"],
                vwap=summary["vwap"],
                fee=summary["fee"],
                fee_currency=summary["fee_currency"],
                maker=summary["maker"],
                status=status.status if status is not None else "Filled",
            )
        if clock() >= deadline:
            raise VenueOrderError(
                f"Bybit order {result.order_id or result.order_link_id} was "
                f"not verifiably filled within {timeout:g}s",
                reason="fill_unconfirmed")
        sleeper(max(0.0, poll))


def confirm_flat(adapter: Any, symbol: str, *, attempts: int = 3,
                 poll: float = 0.25,
                 sleeper: Callable[[float], None] = time.sleep) -> bool:
    """Return True only after Bybit positively reports no position.

    A read failure raises through `get_position`, so it can never be mistaken
    for a successful flattening.
    """
    attempts = max(1, int(attempts))
    for _ in range(attempts):
        if adapter.get_position(symbol) is None:
            return True
        sleeper(max(0.0, poll))
    return False


def existing_position_stop(adapter: Any, symbol: str) -> float:
    """Return the exchange-side stop already attached to a position, if any."""
    try:
        position = adapter.get_position(symbol)
    except VenueReadError:
        raise
    except VenueError as exc:
        raise VenueReadError(
            f"cannot inspect existing Bybit stops for {symbol}: {exc}") from exc
    if position is None:
        return 0.0
    try:
        return float((position.raw or {}).get("stopLoss") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def ensure_catastrophic_stop(adapter: Any, symbol: str, direction: str,
                              reference_price: float,
                              fraction: float = 0.04) -> CatastrophicStop:
    """Attach a wide exchange-side stop after a verified entry.

    This is a runner-death backstop, not the strategy's poll stop. An existing
    nonzero exchange stop is left untouched so a newer wider stop can never
    weaken protection that is already in place. A stop-placement failure is
    returned as a warning because the verified position already exists.
    """
    if direction not in ("long", "short"):
        raise VenueOrderError(f"invalid direction {direction!r}",
                              reason="side_invalid")
    if reference_price <= 0:
        raise VenueOrderError("catastrophic stop needs a positive fill price",
                              reason="stop_missing_reference")
    try:
        current = existing_position_stop(adapter, symbol)
    except VenueError as exc:
        return CatastrophicStop(symbol=symbol, stop_loss=0.0, skipped=True,
                                warning=str(exc))
    if current > 0:
        return CatastrophicStop(symbol=symbol, stop_loss=current, skipped=True)
    stop = (reference_price * (1.0 - fraction) if direction == "long"
            else reference_price * (1.0 + fraction))
    try:
        adapter.set_position_stop(symbol, stop_loss=stop)
    except VenueError as exc:
        return CatastrophicStop(symbol=symbol, stop_loss=stop, skipped=True,
                                warning=str(exc))
    return CatastrophicStop(symbol=symbol, stop_loss=stop)


def size_market_order(adapter: Any, symbol: str, direction: str,
                      target_notional: float, leverage: float) -> SizedOrder:
    """Size a Bybit order from Bybit balances, filters, and execution price.

    Signal prices may come from another feed during migration, so they are not
    trusted for execution sizing. This uses the adapter's instrument filters
    and last price, then rounds down so an entry never exceeds its target.
    """
    if direction not in ("long", "short"):
        raise VenueOrderError(f"invalid direction {direction!r}",
                              reason="side_invalid")
    instrument = adapter.get_instrument(symbol)
    if instrument is None or not instrument.tradable:
        raise VenueOrderError(
            f"{symbol} is not a tradable Bybit USDT linear perp",
            reason="symbol_not_eligible")
    available = adapter.get_available_balance()
    if available is None:
        raise VenueReadError(
            f"Bybit available balance is unknown for {symbol}")
    if available <= 0:
        raise VenueOrderError(
            f"Bybit available ${available:.2f} <= $0 for {symbol}",
            reason="insufficient_margin")
    execution_price = adapter.last_price(symbol) or 0.0
    if execution_price <= 0:
        raise VenueReadError(
            f"Bybit execution price is unknown for {symbol}")
    notional = min(float(target_notional or 0.0),
                   float(available) * float(leverage or 0.0))
    if notional <= 0:
        raise VenueOrderError(f"nonpositive order notional for {symbol}",
                              reason="qty_invalid")
    # Mirror balance-based caps without venue-specific strategy constants.
    notional = min(notional, max(8000.0, float(available) * 0.5 * float(leverage or 0.0)))
    qty = adapter.quantize_qty(notional / execution_price,
                               instrument.qty_step) if hasattr(
        adapter, "quantize_qty") else None
    if qty is None:
        from scripts.exchanges.bybit_adapter import quantize_qty
        qty = quantize_qty(notional / execution_price, instrument.qty_step)
    if float(qty) <= 0:
        raise VenueOrderError(f"qty for {symbol} rounded to zero",
                              reason="qty_invalid")
    return SizedOrder(symbol=instrument.symbol, direction=direction,
                      qty=float(qty), notional=float(qty) * execution_price,
                      execution_price=execution_price, leverage=float(leverage))


def open_verified_market(adapter: Any, symbol: str, direction: str, qty: float,
                         leverage: float, *, link_prefix: str = "bot",
                         timeout: float = 10.0, poll: float = 0.25,
                         catastrophic_fraction: float = 0.04) -> Dict[str, Any]:
    """Open, verify, and protect one Bybit market position.

    The caller remains responsible for ownership, registry, ledger, and risk
    decisions. This function only guarantees that no order is reported as
    successful unless Bybit proves the fill, and that a catastrophic stop is
    attempted after every verified entry.
    """
    adapter.config.require_credentials()
    adapter.config.require_autotrade()
    adapter.require_one_way(symbol)
    adapter.set_leverage(symbol, leverage)
    result = adapter.open_market(symbol, qty, side=direction,
                                 order_link_id=make_link_id(link_prefix))
    verified = verify_market_fill(adapter, result, result.qty,
                                   timeout=timeout, poll=poll)
    stop = ensure_catastrophic_stop(adapter, symbol, direction, verified.vwap,
                                    fraction=catastrophic_fraction)
    return {"order": result, "fill": verified, "stop": stop}


def cancel_owned_orders(adapter: Any, symbol: str, *,
                        link_prefix: str = "bot") -> Dict[str, Any]:
    """Cancel only this bot's resting Bybit orders for one symbol.

    On a shared credential, a symbol-scoped cancel-all can still touch another
    strategy's resting order for the same symbol. Caller-owned orders are
    identified by their bot-scoped order-link prefix; foreign links are left
    untouched. No order write occurs when there is nothing owned to cancel.
    """
    adapter.config.require_credentials()
    orders = adapter.list_open_orders(symbol) or []
    owned = []
    for order in orders:
        link = str((order or {}).get("orderLinkId") or "")
        if link.startswith(f"{link_prefix}-"):
            owned.append(order)
    cancelled: List[str] = []
    failed: List[Dict[str, Any]] = []
    if not owned:
        return {"cancelled": cancelled, "failed": failed, "checked": len(orders)}
    adapter.config.require_autotrade()
    for order in owned:
        try:
            adapter.cancel_order(symbol,
                                 order_id=str(order.get("orderId") or "") or None,
                                 order_link_id=str(order.get("orderLinkId") or "") or None)
            cancelled.append(str(order.get("orderId") or order.get("orderLinkId")))
        except VenueError as exc:
            failed.append({"order": str(order.get("orderId") or
                                        order.get("orderLinkId")),
                           "error": str(exc),
                           "reason": getattr(exc, "reason", "unknown")})
    return {"cancelled": cancelled, "failed": failed, "checked": len(orders)}


def close_verified_market(adapter: Any, symbol: str, *, qty: Optional[float] = None,
                          link_prefix: str = "bot", timeout: float = 10.0,
                          poll: float = 0.25) -> Dict[str, Any]:
    """Close and verify one Bybit position as flat.

    Quantity defaults to the full verified live size inside the adapter.
    Callers must already have established ownership; this function never
    decides ownership.
    """
    adapter.config.require_credentials()
    adapter.config.require_autotrade()
    adapter.require_one_way(symbol)
    result = adapter.close_market(symbol, qty=qty,
                                  order_link_id=make_link_id(link_prefix))
    verified = verify_market_fill(adapter, result, result.qty,
                                   timeout=timeout, poll=poll)
    if not confirm_flat(adapter, symbol):
        raise VenueOrderError(
            f"Bybit close for {symbol} is not verifiably flat",
            reason="flat_unconfirmed")
    return {"order": result, "fill": verified, "flat": True}


_NON_RETRYABLE_REASONS = frozenset({
    "autotrade_disabled",
    "symbol_not_eligible",
    "side_invalid",
    "qty_invalid",
    "notional_too_small",
    "leverage_invalid",
    "leverage_too_high",
    "hedge_mode",
    "unsupported_margin_mode",
    "fee_currency_mismatch",
    "order_link_invalid",
    "order_query_missing_id",
    "fill_query_missing_selector",
    "stop_missing_trigger",
    "stop_missing_reference",
    "cancel_missing_id",
})


def _outcome_from_venue_error(exc: VenueError) -> ExecutionOutcome:
    reason = getattr(exc, "reason", "unknown") or "unknown"
    if reason == "no_position":
        # The desired end state already exists.
        return ExecutionOutcome(venue="bybit", ok=True, error=None,
                                reason=reason, needs_retry=False)
    if reason in _NON_RETRYABLE_REASONS:
        return ExecutionOutcome(venue="bybit", ok=False, error=str(exc),
                                reason=reason, needs_retry=False,
                                refused=True)
    return ExecutionOutcome(venue="bybit", ok=False, error=str(exc),
                            reason=reason, needs_retry=True)


def open_execution_outcome(adapter: Any, symbol: str, direction: str,
                           qty: float, leverage: float, *,
                           link_prefix: str = "bot",
                           timeout: float = 10.0, poll: float = 0.25,
                           catastrophic_fraction: float = 0.04) -> ExecutionOutcome:
    """Open one verified position and normalize success, retry, or refusal."""
    try:
        completed = open_verified_market(
            adapter, symbol, direction, qty, leverage, link_prefix=link_prefix,
            timeout=timeout, poll=poll,
            catastrophic_fraction=catastrophic_fraction)
    except VenueError as exc:
        return _outcome_from_venue_error(exc)
    except Exception as exc:
        return ExecutionOutcome(venue="bybit", ok=False, error=str(exc),
                                reason="unexpected_error", needs_retry=True)
    return ExecutionOutcome(
        venue="bybit", ok=True, order=completed["order"],
        fill=completed["fill"], reason="filled", needs_retry=False)


def close_execution_outcome(adapter: Any, symbol: str, *,
                            qty: Optional[float] = None,
                            link_prefix: str = "bot", timeout: float = 10.0,
                            poll: float = 0.25) -> ExecutionOutcome:
    """Close one verified position and normalize success, retry, or refusal."""
    try:
        completed = close_verified_market(
            adapter, symbol, qty=qty, link_prefix=link_prefix,
            timeout=timeout, poll=poll)
    except VenueError as exc:
        return _outcome_from_venue_error(exc)
    except Exception as exc:
        return ExecutionOutcome(venue="bybit", ok=False, error=str(exc),
                                reason="unexpected_error", needs_retry=True)
    return ExecutionOutcome(
        venue="bybit", ok=True, order=completed["order"],
        fill=completed["fill"], reason="flattened", needs_retry=False)
