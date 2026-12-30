"""Typed validation for trading rules and symbol records.

Safety model:
- Hard ceilings encode Sunand's stated rules (approval always on, base
  capital ceiling, Rs60k/stock, max 8 positions, max 40 orders/day, 5%
  daily-loss kill). No API/NL update can exceed them.
- Changes that *weaken* safety relative to the current value (raising base
  capital from 0, disabling same-day/morning/floor protections, widening
  windows, raising caps within ceilings, resuming, ...) require an explicit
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
    "dip_buy_pct": ("float", 0.5, 15.0),
    "dip_arm_pct": ("float", 0.5, 15.0),
    "dip_rebound_buy_pct": ("float", 0.2, 10.0),
    "dip_window_start": ("hhmm", None, None),
    "dip_window_end": ("hhmm", None, None),
    "dip_reference": ("enum", ("buy_price", "prev_close", "morning_open", "swing_high"), None),
    "allow_dip_add_on_holding": ("bool", None, None),
    "enable_morning_open_dip_sell": ("bool", None, None),
    "morning_open_dip_sell_pct": ("float", 0.2, 10.0),
    "morning_selloff_window_start": ("hhmm", None, None),
    "morning_selloff_window_end": ("hhmm", None, None),
    "morning_rebuy_rebound_pct": ("float", 0.2, 10.0),
    "morning_rebuy_inr_discount": ("float", 0.0, 500.0),
    "morning_rebuy_charge_safe": ("bool", None, None),
    "morning_rebuy_min_discount_pct": ("float", 0.0, 5.0),
    "emergency_sl_pct": ("float", 1.0, 20.0),
    "require_same_day_move": ("bool", None, None),
    "apply_same_day_to_emergency_sl": ("bool", None, None),
    "require_manual_approval": ("bool", None, None),
    "require_indicator_confirm_dip": ("bool", None, None),
    "require_indicator_confirm_rebuy": ("bool", None, None),
    "base_order_capital": ("float", 0.0, 60000.0),
    "max_capital_per_stock": ("float", 0.0, 60000.0),
    "use_conviction_sizing": ("bool", None, None),
    "min_conviction_to_buy": ("int", 35, 100),
    "max_open_positions": ("int", 1, 8),
    "limit_protection_pct": ("float", 0.0, 1.0),
    "morning_window_only": ("bool", None, None),
    "morning_start": ("hhmm", None, None),
    "morning_end": ("hhmm", None, None),
    "enforce_morning_on_exits": ("bool", None, None),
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
    "morning_window_only", "morning_start", "morning_end",
    "include_delivery_charges", "min_conviction_to_buy",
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
    if key in ("base_order_capital", "max_capital_per_stock", "max_open_positions",
               "max_daily_orders", "daily_loss_kill_pct", "limit_protection_pct",
               "scanner_max_stocks", "emergency_sl_pct", "profit_arm_pct",
               "trail_exit_drop_pct", "dip_arm_pct", "dip_buy_pct",
               "morning_open_dip_sell_pct"):
        return float(new) > float(old)
    if key in ("min_conviction_to_buy", "rebound_buy_pct", "dip_rebound_buy_pct",
               "morning_rebuy_rebound_pct", "morning_rebuy_inr_discount",
               "morning_rebuy_min_discount_pct"):
        return float(new) < float(old)
    # Turning a protection off weakens; turning scanner/dip-add on weakens.
    if key in ("sell_if_below_profit_arm", "require_lower_than_sell",
               "require_net_profit_rebuy", "enable_morning_open_dip_sell",
               "morning_rebuy_charge_safe", "require_same_day_move",
               "morning_window_only", "include_delivery_charges",
               "require_indicator_confirm_dip", "require_indicator_confirm_rebuy"):
        return old is True and new is False
    if key in ("allow_dip_add_on_holding", "enable_dynamic_scanner",
               "apply_same_day_to_emergency_sl"):
        return old is False and new is True
    if key in ("dip_window_end", "morning_selloff_window_end", "morning_end"):
        return str(new) > str(old)
    if key in ("dip_window_start", "morning_selloff_window_start", "morning_start"):
        return str(new) < str(old)
    return False


def normalize_rules(rules: Dict[str, Any]) -> Dict[str, Any]:
    """Single source of truth: dip alias + unified morning window."""
    out = dict(rules)
    if "dip_arm_pct" in out:
        out["dip_buy_pct"] = out["dip_arm_pct"]
    # morning_start/end, dip window and selloff window are one window.
    start = out.get("morning_start") or out.get("dip_window_start") or "09:00"
    end = out.get("morning_end") or out.get("dip_window_end") or "10:00"
    for k in ("morning_start", "dip_window_start", "morning_selloff_window_start"):
        out[k] = start
    for k in ("morning_end", "dip_window_end", "morning_selloff_window_end"):
        out[k] = end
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
    # Unify aliases/windows inside the patch itself.
    if "dip_buy_pct" in clean and "dip_arm_pct" not in clean:
        clean["dip_arm_pct"] = clean["dip_buy_pct"]
    if "dip_arm_pct" in clean:
        clean["dip_buy_pct"] = clean["dip_arm_pct"]
    for src, targets in (
        ("morning_start", ("dip_window_start", "morning_selloff_window_start")),
        ("morning_end", ("dip_window_end", "morning_selloff_window_end")),
        ("dip_window_start", ("morning_start", "morning_selloff_window_start")),
        ("dip_window_end", ("morning_end", "morning_selloff_window_end")),
        ("morning_selloff_window_start", ("morning_start", "dip_window_start")),
        ("morning_selloff_window_end", ("morning_end", "dip_window_end")),
    ):
        if src in clean:
            for t in targets:
                clean.setdefault(t, clean[src])
    merged = normalize_rules({**current, **clean})
    if parse_hhmm(merged["morning_end"]) <= parse_hhmm(merged["morning_start"]):
        raise RuleValidationError("morning window end must be after start")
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
