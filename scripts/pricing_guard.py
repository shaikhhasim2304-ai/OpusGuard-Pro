"""Deterministic pricing guardrail and human-approval policy for OpsGuard."""

from __future__ import annotations

import os
import re
from typing import Any

NUMBER_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")
DEFAULT_MIN_USD = 300.0
DEFAULT_MAX_USD = 800.0
DEFAULT_APPROVAL_THRESHOLD_USD = 1000.0


def _extract_numbers(text: str) -> list[float]:
    nums: list[float] = []
    for raw in NUMBER_RE.findall(str(text or "")):
        try:
            val = float(raw.replace(",", ""))
            if val > 0:
                nums.append(val)
        except ValueError:
            continue
    return nums


def parse_budget_range_usd(budget_range: str) -> tuple[float, float]:
    """Parse free-form USD budget strings safely into (min_usd, max_usd)."""
    text = str(budget_range or "").strip()
    nums = _extract_numbers(text)
    if not nums:
        return DEFAULT_MIN_USD, DEFAULT_MAX_USD
    if len(nums) == 1:
        val = nums[0]
        # Convert INR only when explicitly prefixed so USD values are never distorted
        if "inr" in text.lower() or "rs" in text.lower() or "₹" in text:
            val = round(val / 85.0, 2)
        return val, val
    lo, hi = min(nums[0], nums[1]), max(nums[0], nums[1])
    if "inr" in text.lower() or "rs" in text.lower() or "₹" in text:
        lo = round(lo / 85.0, 2)
        hi = round(hi / 85.0, 2)
    return lo, hi


def get_approval_threshold_usd() -> float:
    raw = os.environ.get("APPROVAL_THRESHOLD_USD", str(DEFAULT_APPROVAL_THRESHOLD_USD)).strip()
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_APPROVAL_THRESHOLD_USD


def evaluate_quote(budget_range: str, raw_ai_quote: Any) -> dict[str, Any]:
    """Clamp LLM-generated quote strictly inside client budget range and check approval gate."""
    b_min, b_max = parse_budget_range_usd(budget_range)
    midpoint = round((b_min + b_max) / 2.0, 2)
    raw_str = str(raw_ai_quote or "").strip()
    ai_nums = _extract_numbers(raw_str)

    clamped = False
    reason = "ai-quote-within-budget"
    if not ai_nums:
        quoted = midpoint
        clamped = True
        reason = f"ai-quote-missing->midpoint (${midpoint:,.0f})"
    else:
        ai_val = ai_nums[0] if len(ai_nums) == 1 else (ai_nums[0] + ai_nums[1]) / 2.0
        if ai_val < b_min:
            quoted = b_min
            clamped = True
            reason = f"clamped-up (${ai_val:,.0f}->${b_min:,.0f})"
        elif ai_val > b_max:
            quoted = b_max
            clamped = True
            reason = f"clamped-down (${ai_val:,.0f}->${b_max:,.0f})"
        else:
            quoted = round(ai_val, 2)

    threshold = get_approval_threshold_usd()
    requires_approval = quoted >= threshold or b_max >= threshold

    return {
        "budget_min_usd": b_min,
        "budget_max_usd": b_max,
        "raw_ai_quote": raw_str,
        "quoted_usd": quoted,
        "formatted_quote": f"${quoted:,.0f}",
        "quote_clamped": clamped,
        "quote_reason": reason,
        "requires_approval": requires_approval,
        "approval_threshold_usd": threshold,
    }
