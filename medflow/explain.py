"""Decision intelligence: turns numbers into explanations a pharmacist can act on.

Everything here is deterministic and traceable: each sentence is produced from a
specific measured quantity (cover, lead time, demand surge, expiry loss, ...), so
the platform can always say *why* it flagged something and *which* lever helps.
"""

from typing import Any, Dict, List, Optional

from .config import HORIZON

STATUS_SEVERITY: Dict[str, int] = {
    "critical": 3,
    "warning": 2,
    "watch": 1,
    "ok": 0,
}


def days_txt(n: int) -> str:
    """Format an integer day count with singular/plural suffix."""
    return f"{n} day" if n == 1 else f"{n} days"


def confidence(acc: Optional[float]) -> Dict[str, Any]:
    """Map back-tested forecast accuracy to a user-facing confidence descriptor."""
    if acc is None:
        return {"label": "Limited history", "level": "low", "acc": None}
    rounded_acc = round(acc, 2)
    if acc >= 0.8:
        return {"label": "High confidence", "level": "high", "acc": rounded_acc}
    if acc >= 0.62:
        return {"label": "Medium confidence", "level": "mid", "acc": rounded_acc}
    return {"label": "Low confidence (volatile demand)", "level": "low", "acc": rounded_acc}


def _build_headline(
    name: str,
    stockout_day: Optional[int],
    early_day: Optional[int],
    late_day: Optional[int],
    on_hand: float,
    rate: float,
) -> str:
    if stockout_day is not None:
        low_txt = days_txt(early_day) if early_day is not None else "<1 day"
        high_txt = days_txt(late_day) if late_day is not None else f"{HORIZON}+ days"
        return (
            f"{name} is predicted to run out in about {days_txt(stockout_day)} "
            f"(80% range: {low_txt} to {high_txt})."
        )
    naive_cover = on_hand / max(rate, 0.01)
    capped_cover = min(round(naive_cover), 999)
    return (
        f"{name} is covered for the full {HORIZON}-day horizon "
        f"(about {capped_cover} days at the current rate)."
    )


def _collect_drivers(
    ctx: Any,
    key: str,
    cell_analysis: Dict[str, Any],
    fc: Dict[str, Any],
    med_cost: float,
) -> List[Dict[str, str]]:
    drivers: List[Dict[str, str]] = []
    stockout_day = cell_analysis["stockout"]
    lead_days = cell_analysis["L"]
    on_hand = cell_analysis["on_hand"]
    wasted = cell_analysis["wasted"]
    rate = fc["rate"]
    surge = fc["surge"]

    if stockout_day is not None and stockout_day < lead_days:
        drivers.append({
            "icon": "clock",
            "title": "Replenishment gap",
            "text": (
                f"Supplier lead time is {days_txt(lead_days)} but cover is only "
                f"{days_txt(stockout_day)}, so an order placed today lands "
                f"{days_txt(lead_days - stockout_day)} after stock-out."
            ),
        })
    elif stockout_day is not None and stockout_day < lead_days + 14:
        drivers.append({
            "icon": "clock",
            "title": "Thin replenishment margin",
            "text": (
                f"Cover ({days_txt(stockout_day)}) is close to lead time "
                f"({days_txt(lead_days)}). Any delay at the supplier turns into a stock-out."
            ),
        })

    if surge >= 0.15:
        usable_stock = max(on_hand - wasted, 0.0)
        base_cover = usable_stock / max(fc["base28"], 0.01)
        current_txt = days_txt(stockout_day) if stockout_day is not None else "longer"
        drivers.append({
            "icon": "trend",
            "title": "Demand is accelerating",
            "text": (
                f"Last week's use is {round(100 * surge)}% above the previous four weeks. "
                f"At the old rate stock would last about {round(base_cover)} days; "
                f"at today's rate, {current_txt}."
            ),
        })
    elif surge <= -0.2:
        drivers.append({
            "icon": "trend",
            "title": "Demand is falling",
            "text": (
                f"Last week's use is {round(-100 * surge)}% below the previous four weeks, "
                f"so existing stock will take longer to clear."
            ),
        })

    dow = fc["dow"]
    if max(dow) > 1.2 and on_hand > 0:
        peak_pct = round(100 * (max(dow) - 1.0))
        drivers.append({
            "icon": "calendar",
            "title": "Weekday rhythm",
            "text": (
                f"Demand peaks about {peak_pct}% above average on the busiest weekday, "
                f"so stock drains in steps rather than evenly."
            ),
        })

    if fc["sigma"] > 0.55 * max(rate, 0.2) and rate > 1:
        drivers.append({
            "icon": "noise",
            "title": "Erratic consumption",
            "text": (
                f"Daily use swings by about {fc['sigma']:.1f} units around a mean of "
                f"{rate:.1f}, which widens the stock-out window."
            ),
        })

    if wasted >= 1:
        waste_value = round(wasted * med_cost)
        drivers.append({
            "icon": "hourglass",
            "title": "Expiry will strand stock",
            "text": (
                f"About {round(wasted)} units (INR {waste_value}) will expire before they "
                f"can be used, so effective stock is smaller than the shelf count suggests."
            ),
        })

    if cell_analysis["incoming"] > 0:
        arrival_offsets = sorted(off for off, _, _, _ in ctx.arrivals[key])
        drivers.append({
            "icon": "truck",
            "title": "Inbound stock",
            "text": (
                f"{round(cell_analysis['incoming'])} units are already on the way "
                f"(first lands in {days_txt(arrival_offsets[0])})."
            ),
        })
    elif cell_analysis["status"] in ("critical", "warning"):
        drivers.append({
            "icon": "truck",
            "title": "Nothing inbound",
            "text": "No open purchase order or transfer is heading to this facility.",
        })

    if cell_analysis["status"] == "ok" and wasted < 1 and not drivers:
        drivers.append({
            "icon": "check",
            "title": "Healthy position",
            "text": "Stock comfortably outlasts the supplier lead time at the forecast demand.",
        })

    return drivers


def explain_cell(
    ctx: Any,
    key: str,
    an: Dict[str, Any],
    after: Dict[str, Any],
    final: Dict[str, Any],
    transfers_in: List[Dict[str, Any]],
    transfers_out: List[Dict[str, Any]],
    po: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Generate structured explanation, drivers, peer status, and actions for a cell."""
    fid, mid = key.split("|")
    fac = ctx.facs[fid]
    med = ctx.meds[mid]
    cell_an = an[key]
    fc = ctx.fc[key]
    stockout_day = cell_an["stockout"]
    label_name = f"{med['name']} at {fac['short']}"

    headline = _build_headline(
        label_name,
        stockout_day,
        cell_an["stockout_early"],
        cell_an["stockout_late"],
        cell_an["on_hand"],
        fc["rate"],
    )
    drivers = _collect_drivers(ctx, key, cell_an, fc, med["cost"])

    network_peers: List[Dict[str, Any]] = []
    for peer_key, peer_an in an.items():
        peer_fac_id, peer_med_id = peer_key.split("|")
        if peer_med_id != mid or peer_key == key:
            continue
        network_peers.append({
            "f": peer_fac_id,
            "name": ctx.facs[peer_fac_id]["short"],
            "status": peer_an["status"],
            "cover": peer_an["stockout"],
            "on_hand": round(peer_an["on_hand"]),
            "donatable": round(peer_an["donatable"]),
        })
    network_peers.sort(
        key=lambda row: (-STATUS_SEVERITY.get(row["status"], 0), row["name"])
    )

    actions: List[Dict[str, Any]] = []
    for prop in transfers_in:
        for line in prop["lines"]:
            if line["m"] == mid:
                actions.append({
                    "kind": "transfer_in",
                    "text": (
                        f"Receive {line['qty']} {med['unit']} from {prop['from_short']}, "
                        f"ETA {prop['eta']}"
                    ),
                    "id": prop["id"],
                })
    for prop in transfers_out:
        for line in prop["lines"]:
            if line["m"] == mid:
                reason = (
                    f"rescues {line['rescued']} expiring units"
                    if line["rescued"]
                    else "surplus beyond own need"
                )
                actions.append({
                    "kind": "transfer_out",
                    "text": f"Send {line['qty']} {med['unit']} to {prop['to_short']} ({reason})",
                    "id": prop["id"],
                })
    if po:
        actions.append({
            "kind": "procure",
            "text": f"Order {po['qty']} {med['unit']} ({po['mode']}, ETA {po['eta']})",
            "id": po["id"],
        })
    if not actions and cell_an["status"] in ("critical", "warning"):
        actions.append({
            "kind": "none",
            "text": "No donor with safe surplus found; escalate for emergency purchase.",
        })

    after_stockout = after[key]["stockout"]
    if stockout_day is not None and after_stockout != stockout_day and (
        after_stockout is None or after_stockout > stockout_day
    ):
        outlook: Optional[str] = (
            "After approved transfers: no stock-out inside the horizon."
            if after_stockout is None
            else f"After approved transfers: stock-out moves to day {after_stockout}."
        )
    else:
        outlook = None

    return {
        "headline": headline,
        "drivers": drivers,
        "network": network_peers,
        "actions": actions,
        "confidence": confidence(fc["acc"]),
        "outlook": outlook,
    }


def network_insights(
    ctx: Any,
    an: Dict[str, Any],
    after: Dict[str, Any],
    final: Dict[str, Any],
    proposals: List[Dict[str, Any]],
    proc: Any,
    kpis: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """Synthesize high-level network alerts and operational observations."""
    insights: List[Dict[str, Any]] = []

    critical_items = [(k, a) for k, a in an.items() if a["status"] == "critical"]
    critical_items.sort(key=lambda ka: ka[1]["stockout"] if ka[1]["stockout"] is not None else 999)
    if critical_items:
        top_key, top_an = critical_items[0]
        top_fac, top_med = top_key.split("|")
        urgent_when = (
            days_txt(top_an["stockout"])
            if top_an["stockout"] is not None
            else "an uncertain window"
        )
        plural = "" if len(critical_items) == 1 else "s"
        insights.append({
            "tone": "bad",
            "title": f"{len(critical_items)} critical position{plural}",
            "text": (
                f"Most urgent: {ctx.meds[top_med]['name']} at "
                f"{ctx.facs[top_fac]['short']}, out in {urgent_when}."
            ),
            "key": top_key,
        })

    at_risk_by_fac: Dict[str, List[str]] = {}
    for cell_key, cell_an in an.items():
        if cell_an["status"] in ("critical", "warning"):
            fac_id, med_id = cell_key.split("|")
            at_risk_by_fac.setdefault(fac_id, []).append(med_id)
    if at_risk_by_fac:
        busiest_fac, risky_meds = max(at_risk_by_fac.items(), key=lambda kv: len(kv[1]))
        if len(risky_meds) >= 2:
            sample_names = ", ".join(ctx.meds[m]["name"] for m in risky_meds[:3])
            ellipsis = ", ..." if len(risky_meds) > 3 else ""
            insights.append({
                "tone": "warn",
                "title": f"{ctx.facs[busiest_fac]['short']} is under broad pressure",
                "text": (
                    f"{len(risky_meds)} medicines are at risk there ({sample_names}{ellipsis}). "
                    f"Several at once usually points to a demand event, not a one-off."
                ),
            })

    expiry_before = kpis["expiry_value_before"]
    if expiry_before > 0:
        expiry_saved = kpis["expiry_saved_value"]
        saved_pct = round(100 * expiry_saved / expiry_before)
        insights.append({
            "tone": "warn",
            "title": f"INR {round(expiry_before):,} of stock will expire unused",
            "text": f"Redistribution can rescue about {saved_pct}% of it (INR {round(expiry_saved):,}).",
        })

    lead_gaps = [k for k, a in an.items() if a["stockout"] is not None and a["stockout"] < a["L"]]
    if lead_gaps:
        gap_plural = "" if len(lead_gaps) == 1 else "s"
        insights.append({
            "tone": "info",
            "title": f"{len(lead_gaps)} item{gap_plural} cannot be saved by a standard order",
            "text": (
                "Supplier lead time is longer than predicted cover. "
                "Network transfers or expedited orders are the only levers."
            ),
        })

    if proposals:
        donor_totals: Dict[str, float] = {}
        for prop in proposals:
            donor_totals[prop["from_short"]] = donor_totals.get(prop["from_short"], 0.0) + prop["value"]
        total_val = sum(donor_totals.values())
        top_donor, top_val = max(donor_totals.items(), key=lambda kv: kv[1])
        if total_val > 0 and top_val > 0.5 * total_val and len(proposals) >= 3:
            share_pct = round(100 * top_val / total_val)
            insights.append({
                "tone": "info",
                "title": f"{top_donor} is the network's safety valve",
                "text": (
                    f"It supplies {share_pct}% of proposed transfer value. "
                    f"Losing that hub would remove most of the redistribution capacity."
                ),
            })

    accuracies = sorted(
        ctx.fc[k]["acc"] for k in an if ctx.fc[k]["acc"] is not None
    )
    if accuracies:
        median_acc = round(100 * accuracies[len(accuracies) // 2])
        insights.append({
            "tone": "ok",
            "title": "Forecast reliability",
            "text": f"Median back-tested accuracy is {median_acc}% across {len(accuracies)} series.",
        })

    return insights


