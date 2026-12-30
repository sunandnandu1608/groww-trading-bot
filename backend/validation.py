"""Typed validation for trading rules and symbol records.

Safety model:
- Hard ceilings encode Sunand's stated rules (approval always on, base
  capital ceiling, Rs60k/stock, max 8 positions, max 40 orders/day, 5%
  daily-loss kill). No API/NL update can exceed them.
- Changes that *weaken* safety relative to the current value (raising base
  capital from 0, disabling fall/floor protections,
  raising caps within ceilings, resuming, ...) require an explicit
  confirm flag; callers must preview first.
- Unknown keys are rejected, never silently merged.
"""
from __future__ import annotations

import math
import re
from datetime import date
from typing import Any, Dict, Iterable, List, Tuple

from backend.config import DEFAULT_RULES, parse_hhmm

SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9&.\-]{0,19}$")
EXCHANGES = {"NSE", "BSE"}
SOURCES = {"PORTFOLIO", "WATCHLIST", "SCANNER", "DEMO", "DEMO_SCANNER"}
STATES = {"HOLDING", "UPRUN_TRAILING", "DOWNRUN_WAITING", "DIP_TRAILING", "IDLE_CASH", "STOPPED_COOLDOWN"}

# key -> (kind, lo, hi). kind: float|int|bool|hhmm|enum:...
RULE_SCHEMA: Dict[str, Tuple[str, Any, Any]] = {
    "profit_arm_pct": ("float", 0.5, 25.0),
    "trail_exit_drop_pct": ("float", 0.2, 10.0),
    "sell_if_below_profit_arm": ("bool", None, None),
    "rebound_buy_pct": ("float", 0.2, 10.0),
    "require_lower_than_sell": ("bool", None, None),
    "require_net_profit_rebuy": ("bool", None, None),
    "enable_fall_sell_buyback": ("bool", None, None),
    "fall_sell_from_open_pct": ("float", 0.2, 10.0),
    "fall_rebuy_rebound_pct": ("float", 0.2, 10.0),
    "emergency_sl_pct": ("float", 1.0, 20.0),
    "require_manual_approval": ("bool", None, None),
    "require_indicator_confirm_rebuy": ("bool", None, None),
    "base_order_capital": ("float", 0.0, 60000.0),
    "max_capital_per_stock": ("float", 0.0, 60000.0),
    "use_conviction_sizing": ("bool", None, None),
    "min_conviction_to_buy": ("int", 35, 100),
    "max_open_positions": ("int", 1, 8),
    "limit_protection_pct": ("float", 0.0, 1.0),
    "include_delivery_charges": ("bool", None, None),
    "enable_dynamic_scanner": ("bool", None, None),
    "scanner_max_stocks": ("int", 0, 4),
    "max_daily_orders": ("int", 1, 40),
    "daily_loss_kill_pct": ("float", 0.1, 5.0),
}

# Keys a per-symbol override may never touch (global safety invariants).
SYMBOL_FORBIDDEN = {
    "require_manual_approval", "base_order_capital", "max_capital_per_stock",
    "max_open_positions", "max_daily_orders", "daily_loss_kill_pct",
    "limit_protection_pct", "enable_dynamic_scanner", "scanner_max_stocks",
    "include_delivery_charges", "min_conviction_to_buy",
    "enable_fall_sell_buyback",
}


class RuleValidationError(ValueError):
    pass


def _coerce(key: str, value: Any) -> Any:
    kind, lo, hi = RULE_SCHEMA[key]
    if kind == "bool":
        if not isinstance(value, bool):
            raise RuleValidationError(f"{key} must be true/false")
        return value
    if kind == "hhmm":
        if not isinstance(value, str):
            raise RuleValidationError(f"{key} must be HH:MM")
        try:
            t = parse_hhmm(value)
        except Exception:
            raise RuleValidationError(f"{key} must be HH:MM")
        return f"{t.hour:02d}:{t.minute:02d}"
    if kind == "enum":
        if value not in lo:
            raise RuleValidationError(f"{key} must be one of {sorted(lo)}")
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RuleValidationError(f"{key} must be a number")
    v = float(value)
    if not math.isfinite(v):
        raise RuleValidationError(f"{key} must be finite")
    if v < lo or v > hi:
        raise RuleValidationError(f"{key}={v} outside allowed range [{lo}, {hi}]")
    return int(v) if kind == "int" else v


def _is_weakening(key: str, old: Any, new: Any) -> bool:
    if old == new:
        return False
    # Raising money/caps or loosening a kill threshold weakens safety.
    # Note: the fall auto-execution window (09:15-10:00 IST) is hardcoded in
    # backend.config and is not a rule key, so it can never be widened here.
    if key in ("base_order_capital", "max_capital_per_stock", "max_open_positions",
               "max_daily_orders", "daily_loss_kill_pct", "limit_protection_pct",
               "scanner_max_stocks", "emergency_sl_pct", "profit_arm_pct",
               "trail_exit_drop_pct", "fall_sell_from_open_pct"):
        return float(new) > float(old)
    if key in ("min_conviction_to_buy", "rebound_buy_pct", "fall_rebuy_rebound_pct"):
        return float(new) < float(old)
    # Turning a protection off weakens; turning the scanner on weakens.
    if key in ("sell_if_below_profit_arm", "require_lower_than_sell",
               "require_net_profit_rebuy", "enable_fall_sell_buyback",
               "include_delivery_charges", "require_indicator_confirm_rebuy"):
        return old is True and new is False
    if key in ("enable_dynamic_scanner",):
        return old is False and new is True
    return False


def normalize_rules(rules: Dict[str, Any]) -> Dict[str, Any]:
    """Drop unknown/legacy keys (e.g. removed dip-buy keys from old DBs) and
    force the hard invariants."""
    out = {k: v for k, v in dict(rules).items() if k in RULE_SCHEMA}
    for k, v in DEFAULT_RULES.items():
        out.setdefault(k, v)
    out["require_manual_approval"] = True
    out["include_delivery_charges"] = True
    return out


def validate_rule_patch(
    patch: Dict[str, Any],
    current: Dict[str, Any],
    *,
    confirm_weakening: bool = False,
    symbol_scope: bool = False,
) -> Tuple[Dict[str, Any], List[str]]:
    """Validate a patch. Returns (clean_patch, weakening_keys).
    Raises RuleValidationError on unknown/out-of-range/invariant breaks, and
    on weakening changes without confirm_weakening."""
    if not isinstance(patch, dict) or not patch:
        raise RuleValidationError("rule patch must be a non-empty object")
    if len(patch) > 40:
        raise RuleValidationError("too many rule keys")
    clean: Dict[str, Any] = {}
    for key, value in patch.items():
        if key not in RULE_SCHEMA:
            raise RuleValidationError(f"unknown rule key: {key}")
        if symbol_scope and key in SYMBOL_FORBIDDEN:
            raise RuleValidationError(f"{key} cannot be overridden per-symbol")
        clean[key] = _coerce(key, value)
    if clean.get("require_manual_approval") is False:
        raise RuleValidationError("require_manual_approval cannot be disabled")
    if clean.get("include_delivery_charges") is False:
        raise RuleValidationError("include_delivery_charges cannot be disabled")
    weakening = [k for k, v in clean.items() if _is_weakening(k, current.get(k), v)]
    if weakening and not confirm_weakening:
        raise RuleValidationError(
            "safety-weakening change needs preview + explicit confirm: " + ", ".join(sorted(weakening))
        )
    return clean, weakening


def sanitize_stored_rules(stored: Any) -> Dict[str, Any]:
    """Stored DB rules are untrusted: keep only valid in-range values,
    reset safety-critical keys to defaults if invalid/weakened beyond ceilings."""
    out = dict(DEFAULT_RULES)
    if isinstance(stored, dict):
        for key, value in stored.items():
            if key not in RULE_SCHEMA:
                continue
            try:
                out[key] = _coerce(key, value)
            except RuleValidationError:
                continue
    return normalize_rules(out)


def validate_symbol(symbol: Any) -> str:
    s = str(symbol or "").upper().strip()
    if not SYMBOL_RE.fullmatch(s):
        raise RuleValidationError(f"invalid symbol: {symbol!r}")
    return s


def validate_exchange(exchange: Any) -> str:
    e = str(exchange or "").upper().strip()
    if e not in EXCHANGES:
        raise RuleValidationError(f"invalid exchange: {exchange!r} (NSE/BSE only)")
    return e


def validate_source(source: Any) -> str:
    s = str(source or "WATCHLIST").upper().strip()
    if s not in SOURCES:
        raise RuleValidationError(f"invalid source: {source!r}")
    return s


def validate_date(value: Any, field: str) -> str | None:
    if value is None or value == "":
        return None
    try:
        return date.fromisoformat(str(value)).isoformat()
    except Exception:
        raise RuleValidationError(f"{field} must be YYYY-MM-DD")


def finite_positive(value: Any, field: str, *, allow_zero: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RuleValidationError(f"{field} must be a number")
    v = float(value)
    if not math.isfinite(v) or v < 0 or (v == 0 and not allow_zero):
        raise RuleValidationError(f"{field} must be {'non-negative' if allow_zero else 'positive'}")
    return v
