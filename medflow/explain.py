"""Decision intelligence: turns numbers into explanations a pharmacist can act on.

Everything here is deterministic and traceable: each sentence is produced from a
specific measured quantity (cover, lead time, demand surge, expiry loss, ...), so
the platform can always say *why* it flagged something and *which* lever helps.
"""
from .config import HORIZON


def days_txt(n):
    return "%d day%s" % (n, "" if n == 1 else "s")


def confidence(acc):
    if acc is None:
        return {"label": "Limited history", "level": "low", "acc": None}
    if acc >= 0.8:
        return {"label": "High confidence", "level": "high", "acc": round(acc, 2)}
    if acc >= 0.62:
        return {"label": "Medium confidence", "level": "mid", "acc": round(acc, 2)}
    return {"label": "Low confidence (volatile demand)", "level": "low", "acc": round(acc, 2)}


def explain_cell(ctx, key, an, after, final, transfers_in, transfers_out, po):
    fid, mid = key.split("|")
    fac, med = ctx.facs[fid], ctx.meds[mid]
    a, fc = an[key], ctx.fc[key]
    s, early, late = a["stockout"], a["stockout_early"], a["stockout_late"]
    L = a["L"]
    name = "%s at %s" % (med["name"], fac["short"])
    drivers = []

    if s is not None:
        rng = "%s to %s" % (days_txt(early) if early is not None else "<1 day",
                            days_txt(late) if late is not None else "%d+ days" % HORIZON)
        headline = "%s is predicted to run out in about %s (80%% range: %s)." % (name, days_txt(s), rng)
    else:
        cov = a["on_hand"] / max(fc["rate"], 0.01)
        headline = "%s is covered for the full %d-day horizon (about %d days at the current rate)." % (
            name, HORIZON, min(round(cov), 999))

    if s is not None and s < L:
        drivers.append({"icon": "clock", "title": "Replenishment gap",
                        "text": "Supplier lead time is %s but cover is only %s, so an order placed today lands %s after stock-out." % (
                            days_txt(L), days_txt(s), days_txt(L - s))})
    elif s is not None and s < L + 14:
        drivers.append({"icon": "clock", "title": "Thin replenishment margin",
                        "text": "Cover (%s) is close to lead time (%s). Any delay at the supplier turns into a stock-out." % (
                            days_txt(s), days_txt(L))})
    if fc["surge"] >= 0.15:
        base_cover = max(a["on_hand"] - a["wasted"], 0) / max(fc["base28"], 0.01)
        drivers.append({"icon": "trend", "title": "Demand is accelerating",
                        "text": "Last week's use is %d%% above the previous four weeks. At the old rate stock would last about %d days; at today's rate, %s." % (
                            round(100 * fc["surge"]), round(base_cover), days_txt(s) if s is not None else "longer")})
    elif fc["surge"] <= -0.2:
        drivers.append({"icon": "trend", "title": "Demand is falling",
                        "text": "Last week's use is %d%% below the previous four weeks, so existing stock will take longer to clear." % round(-100 * fc["surge"])})
    d = fc["dow"]
    if max(d) > 1.2 and a["on_hand"] > 0:
        drivers.append({"icon": "calendar", "title": "Weekday rhythm",
                        "text": "Demand peaks about %d%% above average on the busiest weekday, so stock drains in steps rather than evenly." % round(100 * (max(d) - 1))})
    if fc["sigma"] > 0.55 * max(fc["rate"], 0.2) and fc["rate"] > 1:
        drivers.append({"icon": "noise", "title": "Erratic consumption",
                        "text": "Daily use swings by about %.1f units around a mean of %.1f, which widens the stock-out window." % (fc["sigma"], fc["rate"])})
    if a["wasted"] >= 1:
        drivers.append({"icon": "hourglass", "title": "Expiry will strand stock",
                        "text": "About %d units (%s) will expire before they can be used, so effective stock is smaller than the shelf count suggests." % (
                            round(a["wasted"]), "INR %d" % round(a["wasted"] * med["cost"]))})
    if a["incoming"] > 0:
        offs = sorted(off for off, _, _, _ in ctx.arrivals[key])
        drivers.append({"icon": "truck", "title": "Inbound stock",
                        "text": "%d units are already on the way (first lands in %s)." % (round(a["incoming"]), days_txt(offs[0]))})
    elif a["status"] in ("critical", "warning"):
        drivers.append({"icon": "truck", "title": "Nothing inbound", "text": "No open purchase order or transfer is heading to this facility."})
    if a["status"] == "ok" and a["wasted"] < 1 and not drivers:
        drivers.append({"icon": "check", "title": "Healthy position",
                        "text": "Stock comfortably outlasts the supplier lead time at the forecast demand."})

    # network context for the same medicine
    net = []
    for k, o in an.items():
        f2, m2 = k.split("|")
        if m2 != mid or k == key:
            continue
        net.append({"f": f2, "name": ctx.facs[f2]["short"], "status": o["status"], "cover": o["stockout"],
                    "on_hand": round(o["on_hand"]), "donatable": round(o["donatable"])})
    net.sort(key=lambda r: (-{"critical": 3, "warning": 2, "watch": 1, "ok": 0}[r["status"]], r["name"]))

    actions = []
    for p in transfers_in:
        for ln in p["lines"]:
            if ln["m"] == mid:
                actions.append({"kind": "transfer_in", "text": "Receive %d %s from %s, ETA %s" % (
                    ln["qty"], med["unit"], p["from_short"], p["eta"]), "id": p["id"]})
    for p in transfers_out:
        for ln in p["lines"]:
            if ln["m"] == mid:
                actions.append({"kind": "transfer_out", "text": "Send %d %s to %s (%s)" % (
                    ln["qty"], med["unit"], p["to_short"], "rescues %d expiring units" % ln["rescued"] if ln["rescued"] else "surplus beyond own need"),
                    "id": p["id"]})
    if po:
        actions.append({"kind": "procure", "text": "Order %d %s (%s, ETA %s)" % (po["qty"], med["unit"], po["mode"], po["eta"]), "id": po["id"]})
    if not actions and a["status"] in ("critical", "warning"):
        actions.append({"kind": "none", "text": "No donor with safe surplus found; escalate for emergency purchase."})

    if s is not None and after[key]["stockout"] != s and (after[key]["stockout"] is None or after[key]["stockout"] > s):
        outlook = "After approved transfers: %s." % (
            "no stock-out inside the horizon" if after[key]["stockout"] is None else "stock-out moves to day %d" % after[key]["stockout"])
    else:
        outlook = None

    return {"headline": headline, "drivers": drivers, "network": net, "actions": actions,
            "confidence": confidence(fc["acc"]), "outlook": outlook}


def network_insights(ctx, an, after, final, proposals, proc, kpis):
    out = []
    crit = [(k, a) for k, a in an.items() if a["status"] == "critical"]
    crit.sort(key=lambda ka: (ka[1]["stockout"] if ka[1]["stockout"] is not None else 999))
    if crit:
        k, a = crit[0]
        f, m = k.split("|")
        out.append({"tone": "bad", "title": "%d critical position%s" % (len(crit), "" if len(crit) == 1 else "s"),
                    "text": "Most urgent: %s at %s, out in %s." % (
                        ctx.meds[m]["name"], ctx.facs[f]["short"],
                        days_txt(a["stockout"]) if a["stockout"] is not None else "an uncertain window"),
                    "key": k})
    # facility with most trouble
    per = {}
    for k, a in an.items():
        if a["status"] in ("critical", "warning"):
            per.setdefault(k.split("|")[0], []).append(k.split("|")[1])
    if per:
        f, ms = max(per.items(), key=lambda kv: len(kv[1]))
        if len(ms) >= 2:
            names = ", ".join(ctx.meds[m]["name"] for m in ms[:3])
            out.append({"tone": "warn", "title": "%s is under broad pressure" % ctx.facs[f]["short"],
                        "text": "%d medicines are at risk there (%s%s). Several at once usually points to a demand event, not a one-off." % (
                            len(ms), names, ", ..." if len(ms) > 3 else "")})
    if kpis["expiry_value_before"] > 0:
        pct = 0 if kpis["expiry_value_before"] == 0 else round(100 * kpis["expiry_saved_value"] / kpis["expiry_value_before"])
        out.append({"tone": "warn", "title": "INR %s of stock will expire unused" % format(round(kpis["expiry_value_before"]), ","),
                    "text": "Redistribution can rescue about %d%% of it (INR %s)." % (pct, format(round(kpis["expiry_saved_value"]), ","))})
    gaps = [k for k, a in an.items() if a["stockout"] is not None and a["stockout"] < a["L"]]
    if gaps:
        out.append({"tone": "info", "title": "%d item%s cannot be saved by a standard order" % (len(gaps), "" if len(gaps) == 1 else "s"),
                    "text": "Supplier lead time is longer than predicted cover. Network transfers or expedited orders are the only levers."})
    if proposals:
        donors = {}
        for p in proposals:
            donors[p["from_short"]] = donors.get(p["from_short"], 0) + p["value"]
        top, v = max(donors.items(), key=lambda kv: kv[1])
        if v > 0.5 * sum(donors.values()) and len(proposals) >= 3:
            out.append({"tone": "info", "title": "%s is the network's safety valve" % top,
                        "text": "It supplies %d%% of proposed transfer value. Losing that hub would remove most of the redistribution capacity." % round(100 * v / sum(donors.values()))})
    accs = sorted(ctx.fc[k]["acc"] for k in an if ctx.fc[k]["acc"] is not None)
    if accs:
        out.append({"tone": "ok", "title": "Forecast reliability", "text": "Median back-tested accuracy is %d%% across %d series." % (
            round(100 * accs[len(accs) // 2]), len(accs))})
    return out
