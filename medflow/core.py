"""MedFlow platform: state, planning pipeline and every operation the API exposes."""

import csv
import datetime as dt
import io
import json
import math
import os
import re
import threading
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from . import generator
from .config import (
    HORIZON,
    KM_PER_DAY,
    MAX_ACTOR_LEN,
    MAX_AUDIT_ENTRIES,
    MAX_CSV_ROWS,
    REJECT_DAYS,
    REVIEW_DAYS,
    ROAD_FACTOR,
    SERVICE_Z,
)
from .explain import explain_cell, network_insights
from .forecast import forecast
from .generator import draw, iso
from .planner import SEVERITY, consolidate, plan_procurement, plan_transfers
from .simulate import analyze_cell, stock_paths

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,32}$")
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
DEFAULT_SCN: Dict[str, Any] = {"demand_mult": 1.0, "facility": "", "lead_delay": 0}
MAX_HISTORY_LEN = 200
MAX_EVENTS_LEN = 300
MAX_BATCH_QTY = 10_000_000


def _clean_text(val: Any, max_len: int = MAX_ACTOR_LEN) -> str:
    """Strip control characters, neutralize spreadsheet formula prefixes, and clamp length."""
    cleaned = re.sub(r"[\x00-\x1f\x7f]", "", str(val or "")).strip()
    if cleaned.startswith(FORMULA_PREFIXES):
        cleaned = "'" + cleaned
    return cleaned[:max_len]


def _split_key(key: str) -> Tuple[str, str]:
    """Split a '<facility_id>|<medicine_id>' key into its component IDs."""
    fid, mid = key.split("|", 1)
    return fid, mid


def _expiry_tier(days_left: Optional[int], thresholds: Tuple[int, int, int] = (14, 30, 60)) -> Optional[str]:
    """Classify remaining shelf-life days into urgency tiers."""
    if days_left is None:
        return None
    crit_d, warn_d, watch_d = thresholds
    if days_left <= crit_d:
        return "critical"
    if days_left <= warn_d:
        return "warning"
    if days_left <= watch_d:
        return "watch"
    return None


class ApiError(Exception):
    """Domain error mapped to an HTTP status code by the server layer."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class Platform:
    """Thread-safe coordinator managing simulation state, forecasting, planning, and audit logs."""

    def __init__(self, path: Optional[str] = None, profile: str = "network", seed: int = 7) -> None:
        self.lock = threading.RLock()
        self.path = path
        self.version = 0
        self._bundle_cache: Optional[SimpleNamespace] = None
        self._baseline_cache: Optional[Dict[str, Any]] = None
        self.state: Optional[Dict[str, Any]] = self._load_or_generate(path, profile, seed)

    def _load_or_generate(self, path: Optional[str], profile: str, seed: int) -> Dict[str, Any]:
        if path and os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict) and "cells" in loaded:
                    return loaded
            except (OSError, json.JSONDecodeError, TypeError):
                pass
        state = generator.generate(profile, seed)
        self.state = state
        self._save()
        return state

    # ------------------------------------------------------------------ persistence & audit
    def _save(self) -> None:
        if not self.path or self.state is None:
            return
        parent = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(parent, exist_ok=True)
        tmp_path = f"{self.path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(self.state, fh)
        os.replace(tmp_path, self.path)

    def _touch(self) -> None:
        self.version += 1
        self._bundle_cache = None
        self._baseline_cache = None
        self._save()

    def _audit(self, kind: str, text: str, by: str = "system", ref: Optional[str] = None) -> None:
        audit_log = self.state["audit"]
        audit_log.append({
            "day": iso(self.state["today"]),
            "type": kind,
            "by": _clean_text(by, MAX_ACTOR_LEN) or "system",
            "text": _clean_text(text, 240),
            "ref": ref,
        })
        if len(audit_log) > MAX_AUDIT_ENTRIES:
            self.state["audit"] = audit_log[-MAX_AUDIT_ENTRIES:]

    def _record_event(self, day_ord: int, kind: str, fid: str, mid: str, text: str) -> None:
        events = self.state["events"]
        events.append({
            "day": iso(day_ord),
            "type": kind,
            "f": fid,
            "m": mid,
            "text": text,
        })
        if len(events) > MAX_EVENTS_LEN:
            self.state["events"] = events[-MAX_EVENTS_LEN:]

    # ------------------------------------------------------------------ planning pipeline
    def _index_arrivals(self, st: Dict[str, Any], today: int) -> Dict[str, List[Tuple[int, Any, int, str]]]:
        indexed: Dict[str, List[Tuple[int, Any, int, str]]] = {k: [] for k in st["cells"]}
        for order in st["orders"]:
            key = f"{order['f']}|{order['m']}"
            if key in indexed:
                indexed[key].append((max(0, order["arrive"] - today), order["qty"], order["exp"] - today, order["id"]))
        for shipment in st["shipments"]:
            for line in shipment["lines"]:
                key = f"{shipment['to']}|{line['m']}"
                if key in indexed:
                    indexed[key].append((
                        max(0, shipment["arrive"] - today),
                        line["qty"],
                        line["exp"] - today,
                        f"{shipment['id']}-{line['batch']}",
                    ))
        return indexed

    def _build_ctx(self, scn: Dict[str, Any]) -> SimpleNamespace:
        st = self.state
        today = st["today"]
        facs = {f["id"]: f for f in st["facilities"]}
        meds = {m["id"]: m for m in st["medicines"]}
        delay = int(scn.get("lead_delay", 0))
        lead_times = {
            mid: max(1, min(HORIZON - REVIEW_DAYS, med["lead"] + delay))
            for mid, med in meds.items()
        }
        service_z = {mid: SERVICE_Z[med["crit"]] for mid, med in meds.items()}
        rejected = {(r[0], r[1], r[2]) for r in st["rejected"] if r[3] >= today}

        def distance_km(a: str, b: str) -> float:
            fa, fb = facs[a], facs[b]
            return math.hypot(fa["x"] - fb["x"], fa["y"] - fb["y"]) * ROAD_FACTOR

        def transit_days(a: str, b: str) -> int:
            return max(1, math.ceil(distance_km(a, b) / KM_PER_DAY - 1e-9))

        indexed_arrivals = self._index_arrivals(st, today)
        batches: Dict[str, List[Tuple[Any, int, Any]]] = {}
        forecasts: Dict[str, Any] = {}
        target_fac = scn.get("facility", "")

        for key, cell in st["cells"].items():
            fid, _ = _split_key(key)
            mult = scn["demand_mult"] if target_fac in ("", fid) else 1.0
            forecasts[key] = forecast(cell["history"], today - 1, HORIZON, mult)
            batches[key] = [
                (b["qty"], b["exp"] - today, b["id"])
                for b in cell["batches"]
                if b["exp"] >= today
            ]

        return SimpleNamespace(
            today=today,
            facs=facs,
            meds=meds,
            batches=batches,
            arrivals=indexed_arrivals,
            fc=forecasts,
            L=lead_times,
            Z=service_z,
            an={},
            iso=iso,
            rejected=rejected,
            km=distance_km,
            transit=transit_days,
        )

    def _reanalyze_keys(
        self,
        ctx: SimpleNamespace,
        keys: List[str],
        batch_builder: Callable[[str], List[Tuple[Any, int, Any]]],
        arrival_builder: Callable[[str], List[Tuple[int, Any, int, str]]],
        fallback: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        result: Dict[str, Any] = {}
        for key in keys:
            _, mid = _split_key(key)
            nb = batch_builder(key)
            na = arrival_builder(key)
            if fallback is not None and nb == ctx.batches[key] and na == ctx.arrivals[key]:
                result[key] = fallback[key]
            else:
                result[key] = analyze_cell(nb, na, ctx.fc[key], ctx.L[mid], ctx.Z[mid])
        return result

    def _compute(self, scn: Dict[str, Any]) -> SimpleNamespace:
        ctx = self._build_ctx(scn)
        today_iso = iso(ctx.today)
        all_keys = list(ctx.batches.keys())

        an = self._reanalyze_keys(ctx, all_keys, lambda k: ctx.batches[k], lambda k: ctx.arrivals[k])
        ctx.an = an

        transfer_plan = plan_transfers(ctx)
        after = self._reanalyze_keys(
            ctx,
            all_keys,
            lambda k: [tuple(b) for b in transfer_plan["wb"][k]],
            lambda k: transfer_plan["wa"][k],
            fallback=an,
        )
        proposals = consolidate(ctx, transfer_plan["lines"], an, after, today_iso, iso)
        po = plan_procurement(ctx, after, today_iso, iso)

        final = dict(after)
        po_by_key = {p["key"]: p for p in po}
        if po_by_key:
            updated = self._reanalyze_keys(
                ctx,
                list(po_by_key.keys()),
                lambda k: [tuple(b) for b in transfer_plan["wb"][k]],
                lambda k: transfer_plan["wa"][k] + [
                    (po_by_key[k]["eta_off"], po_by_key[k]["qty"], po_by_key[k]["exp_off"], po_by_key[k]["id"])
                ],
            )
            final.update(updated)

        return SimpleNamespace(
            ctx=ctx,
            an=an,
            after=after,
            final=final,
            plan=transfer_plan,
            proposals=proposals,
            po=po,
        )

    def _bundle(self) -> SimpleNamespace:
        if self._bundle_cache is None:
            self._bundle_cache = self._compute(self.state["scenario"])
        return self._bundle_cache

    def _baseline(self) -> Optional[Dict[str, Any]]:
        scn = self.state["scenario"]
        if scn == DEFAULT_SCN:
            return None
        if self._baseline_cache is None:
            baseline_bundle = self._compute(dict(DEFAULT_SCN))
            self._baseline_cache = self._kpis(baseline_bundle)
        return self._baseline_cache

    # ------------------------------------------------------------------ KPIs
    def _resilience(self, an: Dict[str, Any], ctx: SimpleNamespace) -> float:
        weighted_risk = 0.0
        total_weight = 0.0
        for key, cell_an in an.items():
            _, mid = _split_key(key)
            weight = ctx.meds[mid]["crit"]
            weighted_risk += weight * cell_an["risk"]
            total_weight += weight
        return round(max(0.0, 100.0 - 1.6 * weighted_risk / max(total_weight, 1.0)), 1)

    def _kpis(self, bundle: SimpleNamespace) -> Dict[str, Any]:
        ctx, an, after, final = bundle.ctx, bundle.an, bundle.after, bundle.final

        def expiry_value(analyses: Dict[str, Any]) -> float:
            return sum(
                a["wasted"] * ctx.meds[_split_key(k)[1]]["cost"]
                for k, a in analyses.items()
            )

        def count_where(analyses: Dict[str, Any], predicate: Callable[[Dict[str, Any]], bool]) -> int:
            return sum(1 for a in analyses.values() if predicate(a))

        stockout_14 = lambda a: a["stockout"] is not None and a["stockout"] < 14
        at_risk = lambda a: a["status"] in ("critical", "warning")
        ev_before = expiry_value(an)
        ev_after = expiry_value(after)

        return {
            "cells": len(an),
            "critical": count_where(an, lambda a: a["status"] == "critical"),
            "warning": count_where(an, lambda a: a["status"] == "warning"),
            "stockout14": [count_where(an, stockout_14), count_where(after, stockout_14), count_where(final, stockout_14)],
            "at_risk": [count_where(an, at_risk), count_where(after, at_risk), count_where(final, at_risk)],
            "resilience": [self._resilience(an, ctx), self._resilience(after, ctx), self._resilience(final, ctx)],
            "expiry_value_before": round(ev_before),
            "expiry_value_after": round(ev_after),
            "expiry_saved_value": round(max(0.0, ev_before - ev_after)),
            "expiry_units_before": round(sum(a["wasted"] for a in an.values())),
            "transfers": len(bundle.proposals),
            "transfer_value": sum(p["value"] for p in bundle.proposals),
            "transfer_units": sum(p["units"] for p in bundle.proposals),
            "po_lines": len(bundle.po),
            "po_cost": sum(p["cost"] for p in bundle.po),
            "po_expedite": sum(1 for p in bundle.po if p["mode"] == "expedite"),
        }

    # ------------------------------------------------------------------ snapshot & views
    def _index_transfer_keys(self, proposals: List[Dict[str, Any]]) -> Dict[str, List[str]]:
        mapping: Dict[str, Set[str]] = {}
        for prop in proposals:
            for line in prop["lines"]:
                mapping.setdefault(f"{prop['to']}|{line['m']}", set()).add(prop["id"])
                mapping.setdefault(f"{prop['from']}|{line['m']}", set()).add(prop["id"])
        return {k: sorted(ids) for k, ids in mapping.items()}

    def _build_grid_row(
        self,
        key: str,
        bundle: SimpleNamespace,
        transfer_keys: Dict[str, List[str]],
        po_by_key: Dict[str, Dict[str, Any]],
    ) -> Dict[str, Any]:
        ctx, an, after, final = bundle.ctx, bundle.an, bundle.after, bundle.final
        a = an[key]
        _, mid = _split_key(key)
        med = ctx.meds[mid]
        fc = ctx.fc[key]
        expiring_days = [exp for _, exp, bid in ctx.batches[key] if a["wasted_by"].get(bid, 0) >= 1]
        tier = _expiry_tier(min(expiring_days)) if expiring_days else None

        return {
            "on_hand": round(a["on_hand"]),
            "incoming": round(a["incoming"]),
            "rate": round(fc["rate"], 2),
            "cover": a["stockout"],
            "early": a["stockout_early"],
            "late": a["stockout_late"],
            "pL": round(a["pL"], 3),
            "p7": round(a["p7"], 3),
            "risk": round(a["risk"]),
            "status": a["status"],
            "L": a["L"],
            "wasted": round(a["wasted"]),
            "wasted_value": round(a["wasted"] * med["cost"]),
            "tier": tier,
            "surge": round(fc["surge"], 3),
            "acc": None if fc["acc"] is None else round(fc["acc"], 2),
            "donatable": round(a["donatable"]),
            "after": {"status": after[key]["status"], "risk": round(after[key]["risk"]), "cover": after[key]["stockout"]},
            "final": {"status": final[key]["status"], "risk": round(final[key]["risk"]), "cover": final[key]["stockout"]},
            "proposals": transfer_keys.get(key, []),
            "po": po_by_key[key]["id"] if key in po_by_key else None,
        }

    def _build_facilities_summary(self, bundle: SimpleNamespace) -> List[Dict[str, Any]]:
        st = self.state
        ctx, an = bundle.ctx, bundle.an
        facs: List[Dict[str, Any]] = []
        for fac in st["facilities"]:
            prefix = f"{fac['id']}|"
            fac_entries = [(k, a) for k, a in an.items() if k.startswith(prefix)]
            counts = {sev: sum(1 for _, a in fac_entries if a["status"] == sev) for sev in SEVERITY}
            worst = max(SEVERITY, key=lambda sev: SEVERITY[sev] if counts[sev] else -1)
            expiry_val = round(sum(a["wasted"] * ctx.meds[_split_key(k)[1]]["cost"] for k, a in fac_entries))
            facs.append(dict(fac, counts=counts, worst=worst, expiry_value=expiry_val))
        return facs

    def snapshot(self) -> Dict[str, Any]:
        with self.lock:
            bundle = self._bundle()
            ctx, an, after, final = bundle.ctx, bundle.an, bundle.after, bundle.final
            st = self.state
            kpis = self._kpis(bundle)
            transfer_keys = self._index_transfer_keys(bundle.proposals)
            po_by_key = {p["key"]: p for p in bundle.po}
            grid = {key: self._build_grid_row(key, bundle, transfer_keys, po_by_key) for key in an}
            facs = self._build_facilities_summary(bundle)
            insights = network_insights(ctx, an, after, final, bundle.proposals, bundle.po, kpis)
            scn = st["scenario"]

            return {
                "meta": {
                    "today": iso(ctx.today),
                    "profile": st["profile"],
                    "seed": st["seed"],
                    "version": self.version,
                    "day_count": st["day_count"],
                    "scenario": scn,
                    "scenario_active": scn != DEFAULT_SCN,
                    "horizon": HORIZON,
                    "dow": ctx.today % 7,
                },
                "facilities": facs,
                "medicines": st["medicines"],
                "grid": grid,
                "kpis": kpis,
                "baseline": self._baseline(),
                "transfers": bundle.proposals,
                "procurement": self._proc_view(bundle),
                "expiry": self._expiry_view(bundle),
                "insights": insights,
                "audit": list(reversed(st["audit"]))[:60],
                "events": list(reversed(st["events"]))[:40],
                "metrics": st["metrics"],
                "pending": {
                    "orders": [dict(o, arrive_iso=iso(o["arrive"])) for o in st["orders"]],
                    "shipments": [dict(s, arrive_iso=iso(s["arrive"])) for s in st["shipments"]],
                },
            }

    def _proc_view(self, bundle: SimpleNamespace) -> Dict[str, Any]:
        by_med: Dict[str, Dict[str, Any]] = {}
        lines: List[Dict[str, Any]] = []
        for po in bundle.po:
            mid = po["m"]
            med_agg = by_med.setdefault(
                mid,
                {"m": mid, "name": po["name"], "unit": po["unit"], "qty": 0, "cost": 0, "lines": 0},
            )
            med_agg["qty"] += po["qty"]
            med_agg["cost"] += po["cost"]
            med_agg["lines"] += 1

            row = dict(po)
            fin = bundle.final[po["key"]]
            row["after"] = {"status": fin["status"], "cover": fin["stockout"]}
            row["gap_days"] = max(0, po["lead"] - fin["stockout"]) if fin["stockout"] is not None else 0
            lines.append(row)

        lines.sort(key=lambda p: (-SEVERITY[p["priority"]], p["m"], p["f"]))
        return {
            "lines": lines,
            "by_medicine": sorted(by_med.values(), key=lambda m: -m["cost"]),
        }

    def _expiry_action(self, wasted: float, rescued: int, days_left: int) -> str:
        if wasted < 1:
            return "Will be used in time. Keep FEFO order."
        if rescued >= wasted - 0.5:
            return f"Redistribute: {rescued} units go out in a proposed transfer."
        if rescued > 0:
            rem = round(wasted - rescued)
            fallback = "return to supplier or release to a partner facility" if days_left <= 21 else "push to highest-use wards (FEFO)"
            return f"Redistribute {rescued} units; for the remaining {rem}, {fallback}."
        if days_left <= 21:
            return "No network taker. Return to supplier or release to a partner facility now."
        return "Push to highest-use wards, and hold back new orders for this item."

    def _expiry_view(self, bundle: SimpleNamespace) -> Dict[str, Any]:
        ctx = bundle.ctx
        rescued_map: Dict[Tuple[str, str, Any], int] = {}
        for prop in bundle.proposals:
            for line in prop["lines"]:
                for sl in line["slices"]:
                    if sl["kind"] == "expiring":
                        key = (prop["from"], line["m"], sl["batch"])
                        rescued_map[key] = rescued_map.get(key, 0) + sl["qty"]

        rows: List[Dict[str, Any]] = []
        weeks = [{"week": w, "before": 0.0, "after": 0.0} for w in range(13)]

        for key, cell_an in bundle.an.items():
            fid, mid = _split_key(key)
            med = ctx.meds[mid]
            after_an = bundle.after[key]
            for qty, exp_days, batch_id in ctx.batches[key]:
                wasted = cell_an["wasted_by"].get(batch_id, 0.0)
                if wasted < 1 and exp_days > 45:
                    continue
                wasted_after = after_an["wasted_by"].get(batch_id, 0.0)
                rescued = rescued_map.get((fid, mid, batch_id), 0)
                if exp_days <= 90 and wasted >= 1:
                    wk_idx = min(12, exp_days // 7)
                    weeks[wk_idx]["before"] += wasted * med["cost"]
                    weeks[wk_idx]["after"] += wasted_after * med["cost"]

                rows.append({
                    "key": key,
                    "f": fid,
                    "facility": ctx.facs[fid]["short"],
                    "m": mid,
                    "name": med["name"],
                    "unit": med["unit"],
                    "batch": batch_id,
                    "qty": round(qty),
                    "expiry": iso(ctx.today + exp_days),
                    "days_left": exp_days,
                    "wasted": round(wasted),
                    "wasted_after": round(wasted_after),
                    "rescued": rescued,
                    "value": round(wasted * med["cost"]),
                    "action": self._expiry_action(wasted, rescued, exp_days),
                    "tier": _expiry_tier(exp_days, (14, 30, 999)) or "ok",
                })

        rows.sort(key=lambda r: (r["days_left"], -r["value"]))
        for wk in weeks:
            wk["before"] = round(wk["before"])
            wk["after"] = round(wk["after"])
        return {"rows": rows, "weeks": weeks}

    # ------------------------------------------------------------------ detail
    def cell_detail(self, fid: str, mid: str) -> Dict[str, Any]:
        with self.lock:
            bundle = self._bundle()
            ctx = bundle.ctx
            key = f"{fid}|{mid}"
            if key not in bundle.an:
                raise ApiError(404, f"No such stocked item: {key}")

            cell_an, fc = bundle.an[key], ctx.fc[key]
            hist = self.state["cells"][key]["history"][-42:]
            sigma = fc["sigma"]
            mean = fc["mean"][:28]
            band = [[max(0.0, m - 1.28 * sigma), m + 1.28 * sigma] for m in mean]

            paths = stock_paths(ctx.batches[key], ctx.arrivals[key], fc, 45)
            fin_batches = [tuple(x) for x in bundle.plan["wb"][key]]
            fin_arrivals = list(bundle.plan["wa"][key])
            po = next((p for p in bundle.po if p["key"] == key), None)
            if po:
                fin_arrivals.append((po["eta_off"], po["qty"], po["exp_off"], po["id"]))
            paths_after = stock_paths(fin_batches, fin_arrivals, fc, 45)

            tin = [p for p in bundle.proposals if p["to"] == fid and any(ln["m"] == mid for ln in p["lines"])]
            tout = [p for p in bundle.proposals if p["from"] == fid and any(ln["m"] == mid for ln in p["lines"])]
            expl = explain_cell(ctx, key, bundle.an, bundle.after, bundle.final, tin, tout, po)

            batches = [
                {
                    "id": bid,
                    "qty": round(q),
                    "expiry": iso(ctx.today + exp),
                    "days_left": exp,
                    "wasted": round(cell_an["wasted_by"].get(bid, 0)),
                }
                for q, exp, bid in sorted(ctx.batches[key], key=lambda x: x[1])
            ]
            arrivals = [
                {
                    "day": off,
                    "qty": round(q),
                    "kind": "transfer" if aid.startswith("SH") else "order",
                    "id": aid,
                }
                for off, q, _, aid in sorted(ctx.arrivals[key])
            ]
            for prop in tin:
                for ln in prop["lines"]:
                    if ln["m"] == mid:
                        arrivals.append({"day": prop["transit"], "qty": ln["qty"], "kind": "proposed transfer", "id": prop["id"]})
            if po:
                arrivals.append({"day": po["lead"], "qty": po["qty"], "kind": "proposed order", "id": po["id"]})

            return {
                "key": key,
                "facility": ctx.facs[fid],
                "medicine": ctx.meds[mid],
                "analysis": self.snapshot_cell(key, bundle),
                "explain": expl,
                "history": hist,
                "forecast": {
                    "mean": [round(x, 2) for x in mean],
                    "band": [[round(lo, 2), round(hi, 2)] for lo, hi in band],
                },
                "paths": {k: [round(x, 1) for x in v] for k, v in paths.items()},
                "paths_after": {k: [round(x, 1) for x in v] for k, v in paths_after.items()},
                "batches": batches,
                "arrivals": arrivals,
                "today": iso(ctx.today),
                "dow": ctx.today % 7,
                "L": cell_an["L"],
                "rop": round(cell_an["rop"]),
                "target": round(cell_an["S"]),
                "z": ctx.Z[mid],
                "p": {
                    "p7": round(cell_an["p7"], 3),
                    "pL": round(cell_an["pL"], 3),
                    "pW": round(cell_an["pW"], 3),
                },
                "proposals": [p["id"] for p in tin + tout],
                "po": po["id"] if po else None,
            }

    def snapshot_cell(self, key: str, bundle: SimpleNamespace) -> Dict[str, Any]:
        an_item = bundle.an[key]
        after_item = bundle.after[key]
        final_item = bundle.final[key]
        return {
            "on_hand": round(an_item["on_hand"]),
            "incoming": round(an_item["incoming"]),
            "status": an_item["status"],
            "risk": round(an_item["risk"]),
            "cover": an_item["stockout"],
            "early": an_item["stockout_early"],
            "late": an_item["stockout_late"],
            "wasted": round(an_item["wasted"]),
            "donatable": round(an_item["donatable"]),
            "rate": round(an_item["rate"], 2),
            "after": {"status": after_item["status"], "cover": after_item["stockout"], "risk": round(after_item["risk"])},
            "final": {"status": final_item["status"], "cover": final_item["stockout"], "risk": round(final_item["risk"])},
        }

    # ------------------------------------------------------------------ approvals
    def _apply_transfer(self, prop: Dict[str, Any], by: str) -> None:
        st = self.state
        for ln in prop["lines"]:
            cell = st["cells"][f"{prop['from']}|{ln['m']}"]
            for sl in ln["slices"]:
                batch = next((b for b in cell["batches"] if b["id"] == sl["batch"]), None)
                if batch is None or batch["qty"] < sl["qty"]:
                    raise ApiError(409, "Stock changed since this proposal was made. Refresh and review again.")

        st["counters"]["ship"] += 1
        ship_id = f"SH-{st['counters']['ship']:04d}"
        shipped_lines = []
        for ln in prop["lines"]:
            cell = st["cells"][f"{prop['from']}|{ln['m']}"]
            for sl in ln["slices"]:
                batch = next(b for b in cell["batches"] if b["id"] == sl["batch"])
                batch["qty"] -= sl["qty"]
                shipped_lines.append({"m": ln["m"], "qty": sl["qty"], "exp": batch["exp"], "batch": sl["batch"]})
            cell["batches"] = [b for b in cell["batches"] if b["qty"] > 0]

        st["shipments"].append({
            "id": ship_id,
            "from": prop["from"],
            "to": prop["to"],
            "arrive": st["today"] + prop["transit"],
            "lines": shipped_lines,
            "by": by,
            "proposal": prop["id"],
        })
        st["metrics"]["transfers"] += 1
        st["metrics"]["transfer_value"] += prop["value"]
        self._audit(
            "transfer",
            f"Approved transfer {prop['from_short']} to {prop['to_short']}: {prop['units']} units, INR {prop['value']:,}",
            by,
            prop["id"],
        )

    def _apply_po(self, po: Dict[str, Any], by: str) -> None:
        st = self.state
        st["counters"]["ship"] += 1
        st["orders"].append({
            "id": f"PO-{st['counters']['ship']:04d}",
            "f": po["f"],
            "m": po["m"],
            "qty": po["qty"],
            "arrive": st["today"] + po["eta_off"],
            "exp": st["today"] + po["exp_off"],
            "expedite": po["mode"] == "expedite",
            "by": by,
        })
        st["metrics"]["orders"] += 1
        st["metrics"]["order_value"] += po["cost"]
        self._audit(
            "order",
            f"Approved {po['mode']} order: {po['qty']} {po['unit']} of {po['name']} for {po['facility']}",
            by,
            po["id"],
        )

    def approve_transfer(self, pid: str, by: str) -> Dict[str, bool]:
        with self.lock:
            prop = next((p for p in self._bundle().proposals if p["id"] == pid), None)
            if not prop:
                raise ApiError(409, "That proposal is no longer current. Refresh to see the updated plan.")
            self._apply_transfer(prop, by or "Pharmacy in-charge")
            self._touch()
            return {"ok": True}

    def approve_po(self, pid: str, by: str) -> Dict[str, bool]:
        with self.lock:
            po = next((p for p in self._bundle().po if p["id"] == pid), None)
            if not po:
                raise ApiError(409, "That order is no longer current. Refresh to see the updated plan.")
            self._apply_po(po, by or "Procurement officer")
            self._touch()
            return {"ok": True}

    def approve_all(self, kind: str, min_priority: str, by: str) -> Dict[str, Any]:
        with self.lock:
            bundle = self._bundle()
            floor = SEVERITY.get(min_priority, 0)
            approved_count = 0
            if kind in ("transfers", "all"):
                for prop in bundle.proposals:
                    if SEVERITY[prop["priority"]] >= floor:
                        self._apply_transfer(prop, by or "Pharmacy in-charge")
                        approved_count += 1
            if kind in ("orders", "all"):
                for po in bundle.po:
                    if SEVERITY[po["priority"]] >= floor:
                        self._apply_po(po, by or "Procurement officer")
                        approved_count += 1
            if approved_count:
                self._touch()
            return {"ok": True, "approved": approved_count}

    def reject_transfer(self, pid: str, by: str) -> Dict[str, bool]:
        with self.lock:
            prop = next((p for p in self._bundle().proposals if p["id"] == pid), None)
            if not prop:
                raise ApiError(409, "That proposal is no longer current.")
            expiry_day = self.state["today"] + REJECT_DAYS
            for ln in prop["lines"]:
                self.state["rejected"].append([prop["from"], prop["to"], ln["m"], expiry_day])
            self._audit(
                "reject",
                f"Rejected transfer {prop['from_short']} to {prop['to_short']}; searching for alternative donors",
                by or "Pharmacy in-charge",
                pid,
            )
            self._touch()
            return {"ok": True}

    # ------------------------------------------------------------------ simulation controls
    def set_scenario(self, demand_mult: Any, facility: str, lead_delay: Any) -> Dict[str, bool]:
        with self.lock:
            try:
                dm = float(demand_mult)
                ld = int(lead_delay)
            except (TypeError, ValueError) as exc:
                raise ApiError(400, "demand_mult must be a number and lead_delay an integer") from exc
            if not 0.5 <= dm <= 3.0:
                raise ApiError(400, "demand_mult must be between 0.5 and 3.0")
            if not 0 <= ld <= 14:
                raise ApiError(400, "lead_delay must be between 0 and 14 days")
            valid_facs = {f["id"] for f in self.state["facilities"]}
            if facility and facility not in valid_facs:
                raise ApiError(400, "Unknown facility")
            self.state["scenario"] = {"demand_mult": round(dm, 2), "facility": facility or "", "lead_delay": ld}
            self._touch()
            return {"ok": True}

    def advance(self, n: Any) -> Dict[str, bool]:
        with self.lock:
            try:
                days = int(n)
            except (TypeError, ValueError) as exc:
                raise ApiError(400, "days must be an integer") from exc
            if not 1 <= days <= 30:
                raise ApiError(400, "days must be between 1 and 30")
            for _ in range(days):
                self._advance_one()
            self._touch()
            return {"ok": True}

    def _consume_daily_demand(self, meds: Dict[str, Any], facs: Dict[str, Any]) -> None:
        st = self.state
        today = st["today"]
        metrics = st["metrics"]
        for key, cell in st["cells"].items():
            fid, mid = _split_key(key)
            demand = draw(cell["truth"], today, st["anchor"], st["seed"], key)
            cell["history"].append(demand)
            if len(cell["history"]) > MAX_HISTORY_LEN:
                cell["history"] = cell["history"][-MAX_HISTORY_LEN:]

            need = demand
            cell["batches"].sort(key=lambda b: b["exp"])
            for batch in cell["batches"]:
                if need <= 0:
                    break
                taken = min(batch["qty"], need)
                batch["qty"] -= taken
                need -= taken
            cell["batches"] = [b for b in cell["batches"] if b["qty"] > 0]

            if need > 0:
                metrics["unmet_units"] += need
                metrics["unmet_value"] += need * meds[mid]["cost"]
                metrics["stockout_days"] += 1
                self._record_event(
                    today,
                    "stockout",
                    fid,
                    mid,
                    f"{facs[fid]['short']} ran short of {meds[mid]['name']} by {need} {meds[mid]['unit']}",
                )

    def _apply_arrivals_and_expiries(self, meds: Dict[str, Any], facs: Dict[str, Any]) -> None:
        st = self.state
        today = st["today"]
        metrics = st["metrics"]

        arrived_orders = [o for o in st["orders"] if o["arrive"] <= today]
        st["orders"] = [o for o in st["orders"] if o["arrive"] > today]
        for order in arrived_orders:
            cell = st["cells"].get(f"{order['f']}|{order['m']}")
            if cell:
                cell["batches"].append({"id": order["id"], "qty": order["qty"], "exp": order["exp"]})
                self._record_event(
                    today,
                    "arrival",
                    order["f"],
                    order["m"],
                    f"Order of {order['qty']} {meds[order['m']]['name']} arrived at {facs[order['f']]['short']}",
                )

        shipped_transfers = [s for s in st["shipments"] if s["arrive"] <= today]
        st["shipments"] = [s for s in st["shipments"] if s["arrive"] > today]
        for shipment in shipped_transfers:
            for ln in shipment["lines"]:
                cell = st["cells"].get(f"{shipment['to']}|{ln['m']}")
                if cell:
                    cell["batches"].append({
                        "id": f"{shipment['id']}-{ln['batch']}",
                        "qty": ln["qty"],
                        "exp": ln["exp"],
                    })
            self._record_event(
                today,
                "arrival",
                shipment["to"],
                "",
                f"Transfer {shipment['id']} arrived at {facs[shipment['to']]['short']} from {facs[shipment['from']]['short']}",
            )

        for key, cell in st["cells"].items():
            fid, mid = _split_key(key)
            for batch in cell["batches"]:
                if batch["exp"] < today:
                    metrics["wasted_units"] += batch["qty"]
                    metrics["wasted_value"] += batch["qty"] * meds[mid]["cost"]
                    self._record_event(
                        today,
                        "expiry",
                        fid,
                        mid,
                        f"{batch['qty']} {meds[mid]['unit']} of {meds[mid]['name']} expired at {facs[fid]['short']}",
                    )
            cell["batches"] = [b for b in cell["batches"] if b["exp"] >= today]

        st["rejected"] = [r for r in st["rejected"] if r[3] >= today]

    def _advance_one(self) -> None:
        st = self.state
        meds = {m["id"]: m for m in st["medicines"]}
        facs = {f["id"]: f for f in st["facilities"]}
        self._consume_daily_demand(meds, facs)
        st["today"] += 1
        st["day_count"] += 1
        self._apply_arrivals_and_expiries(meds, facs)

    def shock(self, fid: str, mid: str, mult: Any) -> Dict[str, Any]:
        with self.lock:
            st = self.state
            try:
                shock_mult = float(mult)
            except (TypeError, ValueError) as exc:
                raise ApiError(400, "multiplier must be a number") from exc
            if not 0.3 <= shock_mult <= 4.0:
                raise ApiError(400, "multiplier must be between 0.3 and 4.0")
            keys = [
                k for k in st["cells"]
                if _split_key(k)[0] == fid and (mid in ("*", "") or _split_key(k)[1] == mid)
            ]
            if not keys:
                raise ApiError(400, "No stocked item matches that facility and medicine")
            for key in keys:
                st["cells"][key]["truth"]["events"].append({"start": st["today"], "ramp": 3, "mult": shock_mult})
            fac_names = {f["id"]: f["short"] for f in st["facilities"]}
            self._audit(
                "shock",
                f"Injected real demand shock x{shock_mult:.1f} at {fac_names.get(fid, fid)} ({mid or 'all medicines'})",
            )
            self._touch()
            return {"ok": True, "cells": len(keys)}

    def reset(self, profile: str, seed: Any) -> Dict[str, bool]:
        with self.lock:
            if profile not in ("network", "brief"):
                raise ApiError(400, "profile must be 'network' or 'brief'")
            try:
                parsed_seed = int(seed)
            except (TypeError, ValueError) as exc:
                raise ApiError(400, "seed must be an integer") from exc
            self.state = generator.generate(profile, parsed_seed)
            self._touch()
            return {"ok": True}

    # ------------------------------------------------------------------ CSV in / out
    def export_inventory(self) -> str:
        with self.lock:
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(["facility", "medicine", "batch", "qty", "expiry"])
            for key, cell in sorted(self.state["cells"].items()):
                fid, mid = _split_key(key)
                for batch in cell["batches"]:
                    writer.writerow([fid, mid, batch["id"], batch["qty"], iso(batch["exp"])])
            return buf.getvalue()

    def export_consumption(self) -> str:
        with self.lock:
            st = self.state
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(["date", "facility", "medicine", "units"])
            for key, cell in sorted(st["cells"].items()):
                fid, mid = _split_key(key)
                hist_len = len(cell["history"])
                for idx, val in enumerate(cell["history"]):
                    writer.writerow([iso(st["today"] - (hist_len - idx)), fid, mid, val])
            return buf.getvalue()

    def _parse_inventory_csv(self, inventory_csv: str, valid_keys: Set[str]) -> Dict[str, List[Dict[str, Any]]]:
        reader = csv.DictReader(io.StringIO(inventory_csv))
        required = {"facility", "medicine", "batch", "qty", "expiry"}
        if not reader.fieldnames or not required <= set(reader.fieldnames):
            raise ApiError(400, "inventory CSV needs columns: facility, medicine, batch, qty, expiry")
        parsed: Dict[str, List[Dict[str, Any]]] = {}
        for line_no, row in enumerate(reader, start=2):
            if line_no > MAX_CSV_ROWS:
                raise ApiError(400, f"inventory CSV exceeds {MAX_CSV_ROWS} row limit")
            key = f"{(row.get('facility') or '').strip()}|{(row.get('medicine') or '').strip()}"
            if key not in valid_keys:
                raise ApiError(400, f"inventory line {line_no}: unknown facility/medicine {key}")
            batch_id = (row.get("batch") or "").strip() or f"IMP{line_no}"
            if not SAFE_ID_RE.match(batch_id):
                raise ApiError(400, f"inventory line {line_no}: invalid batch ID format")
            try:
                qty = int(float(row["qty"]))
                exp_ord = dt.date.fromisoformat(row["expiry"].strip()).toordinal()
            except (ValueError, TypeError, KeyError) as exc:
                raise ApiError(400, f"inventory line {line_no}: bad qty or expiry (use YYYY-MM-DD)") from exc
            if not 0 <= qty <= MAX_BATCH_QTY:
                raise ApiError(400, f"inventory line {line_no}: qty out of valid range")
            parsed.setdefault(key, []).append({"id": batch_id, "qty": qty, "exp": exp_ord})
        return parsed

    def _parse_consumption_csv(self, consumption_csv: str, valid_keys: Set[str], today_ord: int) -> Dict[str, List[int]]:
        reader = csv.DictReader(io.StringIO(consumption_csv))
        required = {"date", "facility", "medicine", "units"}
        if not reader.fieldnames or not required <= set(reader.fieldnames):
            raise ApiError(400, "consumption CSV needs columns: date, facility, medicine, units")
        daily_by_key: Dict[str, Dict[int, int]] = {}
        for line_no, row in enumerate(reader, start=2):
            key = f"{row['facility'].strip()}|{row['medicine'].strip()}"
            if key not in valid_keys:
                raise ApiError(400, f"consumption line {line_no}: unknown facility/medicine {key}")
            try:
                day_ord = dt.date.fromisoformat(row["date"].strip()).toordinal()
                units = max(0, int(float(row["units"])))
            except (ValueError, TypeError) as exc:
                raise ApiError(400, f"consumption line {line_no}: bad date or units") from exc
            if day_ord >= today_ord:
                raise ApiError(400, f"consumption line {line_no}: dates must be before today ({iso(today_ord)})")
            per_day = daily_by_key.setdefault(key, {})
            per_day[day_ord] = per_day.get(day_ord, 0) + units

        histories: Dict[str, List[int]] = {}
        for key, day_map in daily_by_key.items():
            start_ord, end_ord = min(day_map), today_ord - 1
            series = [day_map.get(d, 0) for d in range(start_ord, end_ord + 1)]
            if len(series) < 14:
                raise ApiError(400, f"{key} needs at least 14 days of consumption history")
            histories[key] = series[-MAX_HISTORY_LEN:]
        return histories

    def import_csv(self, inventory_csv: Optional[str], consumption_csv: Optional[str]) -> Dict[str, Any]:
        with self.lock:
            st = self.state
            valid_keys = set(st["cells"])
            new_inv = self._parse_inventory_csv(inventory_csv, valid_keys) if inventory_csv else {}
            new_hist = self._parse_consumption_csv(consumption_csv, valid_keys, st["today"]) if consumption_csv else {}

            for key, batch_list in new_inv.items():
                st["cells"][key]["batches"] = [b for b in batch_list if b["qty"] > 0]
            for key, hist in new_hist.items():
                st["cells"][key]["history"] = hist

            self._audit(
                "import",
                f"Imported data: {len(new_inv)} inventory series, {len(new_hist)} consumption series",
                "user",
            )
            self._touch()
            return {"ok": True, "inventory_series": len(new_inv), "consumption_series": len(new_hist)}