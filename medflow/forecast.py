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


def dow_factors(hist: Sequence[float], end_ord: int, window: int = 56) -> List[float]:
    k = min(len(hist), window)
    if k < 14:
        return [1.0] * 7
    seg = hist[-k:]
    sums = [0.0] * 7
    cnt = [0] * 7
    for i, v in enumerate(seg):
        d = (end_ord - (k - 1 - i)) % 7
        sums[d] += max(0.0, float(v))
        cnt[d] += 1
    overall = _mean(seg)
    if overall <= 1e-9:
        return [1.0] * 7
    raw = [(sums[d] / cnt[d]) / overall if cnt[d] else 1.0 for d in range(7)]
    f = [max(0.35, 1.0 + 0.6 * (x - 1.0)) for x in raw]
    m = _mean(f)
    return [x / m for x in f] if m > 1e-9 else [1.0] * 7


def fit(
    hist: Sequence[float],
    end_ord: int,
    alpha: float = 0.3,
    beta: float = 0.08,
    phi: float = 0.92,
) -> Dict[str, Any]:
    clean = [max(0.0, float(x)) for x in hist] if hist else [0.0]
    n = len(clean)
    f = dow_factors(clean, end_ord)
    ds = [clean[i] / f[(end_ord - (n - 1 - i)) % 7] for i in range(n)]
    seed_n = min(7, n)
    level = _mean(ds[:seed_n])
    trend = 0.0
    errs: List[float] = []
    for i, y in enumerate(ds):
        pred = level + phi * trend
        if i >= seed_n:
            errs.append((y - pred) * f[(end_ord - (n - 1 - i)) % 7])
        nl = alpha * y + (1.0 - alpha) * pred
        trend = beta * (nl - level) + (1.0 - beta) * phi * trend
        level = nl
    tail = errs[-56:]
    if len(tail) >= 7:
        sigma = math.sqrt(sum(e * e for e in tail) / len(tail))
    else:
        sigma = math.sqrt(max(level, 0.25))
    sigma = max(sigma, 0.25 * math.sqrt(max(level, 0.2)))
    return {
        "level": level,
        "trend": trend,
        "f": f,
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
    L: float = model["level"]
    T: float = model["trend"]
    f: List[float] = model["f"]
    phi: float = model["phi"]
    sigma: float = model["sigma"]
    alpha: float = model["alpha"]
    mean: List[float] = []
    cum: List[float] = [0.0]
    csd: List[float] = [0.0]
    damp = 0.0
    for h in range(1, max(0, int(H)) + 1):
        damp += phi ** h
        base = max(0.0, L + damp * T)
        m = base * f[(end_ord + h) % 7] * mult
        mean.append(m)
        cum.append(cum[-1] + m)
        csd.append(mult * math.sqrt(h * sigma * sigma + (alpha * sigma * h) ** 2))
    return mean, cum, csd


def backtest(hist: Sequence[float], end_ord: int, hold: int = 14) -> Optional[float]:
    """Weekly-bucket WAPE over the last `hold` days -> accuracy in [0, 1] or None."""
    if len(hist) < 56 + hold:
        return None
    train = hist[:-hold]
    m = fit(train, end_ord - hold)
    _, cum, _ = predict(m, end_ord - hold, hold)
    a1, a2 = sum(hist[-14:-7]), sum(hist[-7:])
    p1, p2 = cum[7], cum[14] - cum[7]
    denom = a1 + a2
    if denom <= 1e-9:
        return None
    return max(0.0, 1.0 - (abs(a1 - p1) + abs(a2 - p2)) / denom)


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
