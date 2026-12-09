"""Demand forecasting.

Damped-trend exponential smoothing (Holt) on a weekday-adjusted series, with an
honest uncertainty model:
  * weekday factors are estimated from the last 8 weeks and shrunk towards 1
  * the level/trend are smoothed on the de-seasonalised series
  * sigma is the RMS one-step-ahead error in real units
  * cumulative-demand uncertainty grows as sqrt(h) (random day-to-day noise)
    plus a linear term (level uncertainty), so far-horizon bands widen realistically

A rolling-origin back-test (hold out the last 14 days) reports forecast accuracy,
which the UI turns into a confidence label next to every prediction.
"""

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple


def _mean(xs: Sequence[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def _normalise_weights(weights: List[float]) -> List[float]:
    total = sum(weights)
    if total <= 1e-9:
        return [1.0 / len(weights)] * len(weights)
    return [w / total for w in weights]


def dow_factors(hist: Sequence[float], end_ord: int, window: int = 56) -> List[float]:
    """Estimate shrunk day-of-week multipliers from recent history."""
    sample_len = min(len(hist), window)
    if sample_len < 14:
        return [1.0] * 7

    segment = hist[-sample_len:]
    day_sums = [0.0] * 7
    day_counts = [0] * 7
    start_offset = sample_len - 1

    for idx, raw_val in enumerate(segment):
        dow = (end_ord - (start_offset - idx)) % 7
        day_sums[dow] += max(0.0, float(raw_val))
        day_counts[dow] += 1

    overall_mean = _mean(segment)
    if overall_mean <= 1e-9:
        return [1.0] * 7

    raw_factors = [
        (day_sums[d] / day_counts[d]) / overall_mean if day_counts[d] else 1.0
        for d in range(7)
    ]
    shrunk = [max(0.35, 1.0 + 0.6 * (factor - 1.0)) for factor in raw_factors]
    mean_factor = _mean(shrunk)
    if mean_factor <= 1e-9:
        return [1.0] * 7
    return [factor / mean_factor for factor in shrunk]


def fit(
    hist: Sequence[float],
    end_ord: int,
    alpha: float = 0.3,
    beta: float = 0.08,
    phi: float = 0.92,
) -> Dict[str, Any]:
    """Fit a damped-trend Holt model on weekday-adjusted demand history."""
    clean = [max(0.0, float(x)) for x in hist] if hist else [0.0]
    n = len(clean)
    factors = dow_factors(clean, end_ord)
    deseasonalised = [
        clean[i] / factors[(end_ord - (n - 1 - i)) % 7]
        for i in range(n)
    ]

    seed_n = min(7, n)
    level = _mean(deseasonalised[:seed_n])
    trend = 0.0
    step_errors: List[float] = []

    for i, y in enumerate(deseasonalised):
        pred = level + phi * trend
        if i >= seed_n:
            dow_mult = factors[(end_ord - (n - 1 - i)) % 7]
            step_errors.append((y - pred) * dow_mult)
        next_level = alpha * y + (1.0 - alpha) * pred
        trend = beta * (next_level - level) + (1.0 - beta) * phi * trend
        level = next_level

    recent_errors = step_errors[-56:]
    if len(recent_errors) >= 7:
        sigma = math.sqrt(sum(err * err for err in recent_errors) / len(recent_errors))
    else:
        sigma = math.sqrt(max(level, 0.25))

    sigma = max(sigma, 0.25 * math.sqrt(max(level, 0.2)))
    return {
        "level": level,
        "trend": trend,
        "f": factors,
        "sigma": sigma,
        "alpha": alpha,
        "phi": phi,
    }


def predict(
    model: Dict[str, Any],
    end_ord: int,
    H: int,
    mult: float = 1.0,
) -> Tuple[List[float], List[float], List[float]]:
    """Forecast days end_ord+1 .. end_ord+H.

    Returns mean[0..H-1], cum[0..H] (cumulative expected demand) and
    csd[0..H] (std-dev of cumulative demand).
    """
    level: float = model["level"]
    trend: float = model["trend"]
    factors: List[float] = model["f"]
    phi: float = model["phi"]
    sigma: float = model["sigma"]
    alpha: float = model["alpha"]

    mean: List[float] = []
    cum: List[float] = [0.0]
    csd: List[float] = [0.0]
    damped_trend_sum = 0.0
    horizon_days = max(0, int(H))

    for h in range(1, horizon_days + 1):
        damped_trend_sum += phi ** h
        base_demand = max(0.0, level + damped_trend_sum * trend)
        daily_mean = base_demand * factors[(end_ord + h) % 7] * mult
        mean.append(daily_mean)
        cum.append(cum[-1] + daily_mean)
        step_var = h * sigma * sigma + (alpha * sigma * h) ** 2
        csd.append(mult * math.sqrt(step_var))

    return mean, cum, csd


def backtest(hist: Sequence[float], end_ord: int, hold: int = 14) -> Optional[float]:
    """Weekly-bucket WAPE over the last `hold` days -> accuracy in [0, 1] or None."""
    if len(hist) < 56 + hold:
        return None
    train = hist[:-hold]
    model = fit(train, end_ord - hold)
    _, cum, _ = predict(model, end_ord - hold, hold)
    actual_w1, actual_w2 = sum(hist[-14:-7]), sum(hist[-7:])
    pred_w1, pred_w2 = cum[7], cum[14] - cum[7]
    total_actual = actual_w1 + actual_w2
    if total_actual <= 1e-9:
        return None
    ape = abs(actual_w1 - pred_w1) + abs(actual_w2 - pred_w2)
    return max(0.0, 1.0 - ape / total_actual)


def forecast(
    hist: Sequence[float],
    end_ord: int,
    H: int,
    mult: float = 1.0,
) -> Dict[str, Any]:
    """hist[-1] is the demand observed on day `end_ord` (yesterday)."""
    model = fit(hist, end_ord)
    mean, cum, csd = predict(model, end_ord, H, mult)
    recent7 = _mean(hist[-7:]) if hist else 0.0
    base28 = _mean(hist[-35:-7]) if len(hist) >= 35 else _mean(hist[:-7])
    surge = (recent7 / base28 - 1.0) if base28 > 0.05 else 0.0
    rate = cum[7] / 7.0 if len(cum) > 7 else (cum[-1] / max(1, len(cum) - 1))
    return {
        "mean": mean,
        "cum": cum,
        "csd": csd,
        "model": model,
        "mult": mult,
        "sigma": model["sigma"],
        "acc": backtest(hist, end_ord),
        "surge": surge,
        "base28": base28,
        "recent7": recent7,
        "rate": rate,
        "dow": model["f"],
    }
