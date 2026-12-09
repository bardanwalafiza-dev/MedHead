import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request
from typing import Any, Dict, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["MEDFLOW_QUIET"] = "1"

from medflow.core import ApiError, Platform
from medflow.forecast import forecast
from medflow.server import serve
from medflow.simulate import prob_within, simulate


def total_units(platform: Platform) -> int:
    """Count all inventory units currently on hand or in transit."""
    state = platform.state
    on_hand = sum(
        batch["qty"]
        for cell in state["cells"].values()
        for batch in cell["batches"]
    )
    in_transit = sum(
        line["qty"]
        for shipment in state["shipments"]
        for line in shipment["lines"]
    )
    return on_hand + in_transit


class ForecastTests(unittest.TestCase):
    def test_flat_series(self) -> None:
        hist = [10] * 100
        fc = forecast(hist, 700, 30)
        self.assertAlmostEqual(fc["cum"][7] / 7, 10, delta=0.5)
        self.assertTrue(all(fc["csd"][i] <= fc["csd"][i + 1] for i in range(30)))

    def test_trend_is_picked_up(self) -> None:
        hist = [10] * 60 + [int(10 + i * 0.5) for i in range(30)]
        fc = forecast(hist, 700, 14)
        self.assertGreater(fc["cum"][7] / 7, 12)

    def test_weekday_pattern(self) -> None:
        hist = [20 if (700 - 119 + i) % 7 == 1 else 10 for i in range(120)]
        fc = forecast(hist, 700, 14)
        peaks = [i for i, mean_val in enumerate(fc["mean"]) if mean_val > 14]
        self.assertTrue(peaks and all((701 + i) % 7 == 1 for i in peaks))


class SimulationTests(unittest.TestCase):
    def test_stockout_day_matches_brief_example(self) -> None:
        cumd = [1.25 * t for t in range(31)]
        res = simulate([(5, 100, "a")], [], cumd, 30)
        self.assertEqual(res["stockout"], 4)

    def test_expiry_waste(self) -> None:
        cumd = [2.0 * t for t in range(61)]
        res = simulate([(60, 22, "a"), (40, 180, "b")], [], cumd, 60)
        self.assertAlmostEqual(res["wasted_by"]["a"], 60 - 2.0 * 23, delta=2.01)

    def test_arrival_prevents_stockout(self) -> None:
        cumd = [1.0 * t for t in range(31)]
        self.assertIsNotNone(simulate([(5, 100, "a")], [], cumd, 30)["stockout"])
        self.assertIsNone(simulate([(5, 100, "a")], [(4, 40, 100, "b")], cumd, 30)["stockout"])

    def test_probability_monotone(self) -> None:
        cum = [10.0 * t for t in range(31)]
        csd = [3.0 * (t ** 0.5) * 2 for t in range(31)]
        early_prob = prob_within([(60, 99, "a")], [], cum, csd, 5)
        later_prob = prob_within([(60, 99, "a")], [], cum, csd, 10)
        self.assertLess(early_prob, later_prob)
        self.assertGreater(later_prob, 0.5)


class PlatformBriefTests(unittest.TestCase):
    def setUp(self) -> None:
        self.platform = Platform(profile="brief", seed=3)

    def test_flagship_example(self) -> None:
        snap = self.platform.snapshot()
        cell_a = snap["grid"]["FA|MX"]
        self.assertEqual(cell_a["status"], "critical")
        self.assertIn(cell_a["cover"], (3, 4, 5))
        self.assertGreater(snap["grid"]["FB|MX"]["wasted"], 5)
        matching_transfers = [
            t for t in snap["transfers"] if t["from"] == "FB" and t["to"] == "FA"
        ]
        self.assertTrue(matching_transfers and any(line["m"] == "MX" for line in matching_transfers[0]["lines"]))
        self.assertTrue(
            all(check["state"] != "fail" for t in snap["transfers"] for check in t["checks"])
        )
        self.assertEqual(snap["grid"]["FA|MX"]["after"]["status"], "ok")

    def test_transfers_conserve_units_and_never_go_negative(self) -> None:
        before = total_units(self.platform)
        self.platform.approve_all("transfers", "ok", "tester")
        self.assertEqual(total_units(self.platform), before)
        self.platform.advance(3)
        for cell in self.platform.state["cells"].values():
            self.assertTrue(all(batch["qty"] >= 0 for batch in cell["batches"]))

    def test_platform_prevents_shortages(self) -> None:
        idle = Platform(profile="brief", seed=3)
        idle.advance(14)

        acted = Platform(profile="brief", seed=3)
        acted.approve_all("all", "ok", "tester")
        acted.advance(14)

        self.assertLess(acted.state["metrics"]["unmet_units"], idle.state["metrics"]["unmet_units"])
        self.assertLess(
            acted.state["metrics"]["wasted_units"],
            idle.state["metrics"]["wasted_units"] + 1,
        )

    def test_reject_proposes_alternative_or_none(self) -> None:
        snap = self.platform.snapshot()
        transfer = snap["transfers"][0]
        self.platform.reject_transfer(transfer["id"], "tester")
        next_snap = self.platform.snapshot()
        routes = {(item["from"], item["to"]) for item in next_snap["transfers"]}
        self.assertNotIn((transfer["from"], transfer["to"]), routes)

    def test_stale_proposal_is_refused(self) -> None:
        snap = self.platform.snapshot()
        prop_id = snap["transfers"][0]["id"]
        self.platform.approve_transfer(prop_id, "tester")
        with self.assertRaises(ApiError) as ctx:
            self.platform.approve_transfer(prop_id, "tester")
        self.assertEqual(ctx.exception.status, 409)

    def test_scenario_validation_and_effect(self) -> None:
        base_risk = self.platform.snapshot()["kpis"]["at_risk"][0]
        self.platform.set_scenario(2.0, "", 0)
        high_demand_risk = self.platform.snapshot()["kpis"]["at_risk"][0]
        self.assertGreaterEqual(high_demand_risk, base_risk)
        with self.assertRaises(ApiError):
            self.platform.set_scenario(9, "", 0)
        with self.assertRaises(ApiError):
            self.platform.set_scenario(1, "NOPE", 0)

    def test_determinism(self) -> None:
        sim_a = Platform(profile="brief", seed=11)
        sim_b = Platform(profile="brief", seed=11)
        sim_a.advance(5)
        sim_b.advance(5)
        self.assertEqual(
            json.dumps(sim_a.state["cells"], sort_keys=True),
            json.dumps(sim_b.state["cells"], sort_keys=True),
        )

    def test_import_validation(self) -> None:
        with self.assertRaises(ApiError):
            self.platform.import_csv("facility,medicine\nFA,MX\n", "")
        with self.assertRaises(ApiError):
            self.platform.import_csv("facility,medicine,batch,qty,expiry\nZZ,MX,b1,5,2027-01-01\n", "")
        result = self.platform.import_csv("facility,medicine,batch,qty,expiry\nFA,MX,b1,50,2027-03-01\n", "")
        self.assertEqual(result["inventory_series"], 1)
        self.assertEqual(self.platform.snapshot()["grid"]["FA|MX"]["on_hand"], 50)

    def test_export_roundtrip(self) -> None:
        inv_csv = self.platform.export_inventory()
        cons_csv = self.platform.export_consumption()
        self.platform.import_csv(inv_csv, cons_csv)
        self.assertEqual(self.platform.snapshot()["grid"]["FA|MX"]["on_hand"], 5)


class PlatformNetworkTests(unittest.TestCase):
    def test_planted_stories_are_detected(self) -> None:
        plat = Platform(profile="network", seed=7)
        snap = plat.snapshot()
        grid = snap["grid"]
        self.assertIn(grid["F3|M03"]["status"], ("critical", "warning"))
        self.assertGreater(grid["F3|M03"]["surge"], 0.3)
        self.assertGreater(grid["F1|M08"]["wasted"], 100)
        self.assertLess(snap["kpis"]["at_risk"][2], snap["kpis"]["at_risk"][0])
        self.assertLess(snap["kpis"]["expiry_value_after"], snap["kpis"]["expiry_value_before"])

    def test_capacity_respected(self) -> None:
        plat = Platform(profile="network", seed=7)
        for transfer in plat.snapshot()["transfers"]:
            ambient_vol = sum(line["volume"] for line in transfer["lines"] if not line["cold"])
            cold_vol = sum(line["volume"] for line in transfer["lines"] if line["cold"])
            self.assertLessEqual(ambient_vol, 800 + 1)
            self.assertLessEqual(cold_vol, 240 + 1)

    def test_cell_detail(self) -> None:
        plat = Platform(profile="network", seed=7)
        detail = plat.cell_detail("F3", "M03")
        self.assertEqual(len(detail["paths"]["exp"]), 46)
        self.assertTrue(detail["explain"]["headline"])
        with self.assertRaises(ApiError):
            plat.cell_detail("F6", "M06")

    def test_advance_30_days_stays_consistent(self) -> None:
        plat = Platform(profile="network", seed=5)
        plat.approve_all("all", "ok", "tester")
        plat.advance(30)
        snap = plat.snapshot()
        self.assertEqual(snap["meta"]["day_count"], 30)
        for cell in plat.state["cells"].values():
            self.assertTrue(
                all(batch["qty"] > 0 and batch["exp"] >= plat.state["today"] for batch in cell["batches"])
            )


class _HttpTestCase(unittest.TestCase):
    httpd: Any
    platform: Platform
    port: int
    worker: threading.Thread

    @classmethod
    def setUpClass(cls) -> None:
        cls.httpd, cls.platform = serve("127.0.0.1", 0, None)
        cls.port = cls.httpd.server_address[1]
        cls.worker = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.worker.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def request_json(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> Tuple[int, bytes, Dict[str, str]]:
        headers = {"Content-Type": "application/json"}
        if extra_headers:
            headers.update(extra_headers)
        payload = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            method=method,
            data=payload,
            headers=headers,
        )
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as err:
            return err.code, err.read(), dict(err.headers)


class ApiTests(_HttpTestCase):
    def test_snapshot_and_static(self) -> None:
        status, body, _ = self.request_json("GET", "/api/snapshot")
        self.assertEqual(status, 200)
        self.assertIn("grid", json.loads(body))

        status, _, _ = self.request_json("GET", "/")
        self.assertEqual(status, 200)

    def test_errors_are_json(self) -> None:
        status, body, _ = self.request_json("POST", "/api/scenario", {"demand_mult": 99})
        self.assertEqual(status, 400)
        self.assertIn("error", json.loads(body))

        for bad_path, expected_code in (
            ("/api/nope", 404),
            ("/../../etc/passwd", 404),
            ("/api/cell?f=%27&m=x", 400),
        ):
            code, _, _ = self.request_json("GET", bad_path)
            self.assertEqual(code, expected_code)

    def test_flow(self) -> None:
        self.request_json("POST", "/api/reset", {"profile": "brief", "seed": 3})
        _, body, _ = self.request_json("GET", "/api/snapshot")
        prop_id = json.loads(body)["transfers"][0]["id"]

        status, _, _ = self.request_json("POST", f"/api/transfers/{prop_id}/approve", {"by": "Dr. Rao"})
        self.assertEqual(status, 200)

        status, _, _ = self.request_json("POST", "/api/advance", {"days": 2})
        self.assertEqual(status, 200)

        status, body, _ = self.request_json("GET", "/api/export/inventory.csv")
        self.assertIn(b"facility,medicine", body)


class SecurityAndEdgeCaseTests(unittest.TestCase):
    def test_zero_demand_and_short_history_edge_cases(self) -> None:
        fc_zero = forecast([0] * 30, 700, 14)
        self.assertEqual(fc_zero["rate"], 0.0)
        self.assertIsNone(fc_zero["acc"])
        res = simulate([(10, 5, "b1")], [], fc_zero["cum"], 14)
        self.assertIsNone(res["stockout"])
        self.assertEqual(res["wasted_total"], 10.0)

    def test_csv_injection_and_malformed_batch_blocked(self) -> None:
        plat = Platform(profile="brief", seed=3)
        for bad_csv in (
            "facility,medicine,batch,qty,expiry\nFA,MX,=CMD|' /C calc'!A0,5,2027-01-01\n",
            "facility,medicine,batch,qty,expiry\nFA,MX,B1,-10,2027-01-01\n",
        ):
            with self.assertRaises(ApiError):
                plat.import_csv(bad_csv, "")

    def test_cold_chain_facilities_respected(self) -> None:
        plat = Platform(profile="network", seed=7)
        snap = plat.snapshot()
        self.assertNotIn("F2|M06", snap["grid"])
        self.assertNotIn("F6|M06", snap["grid"])
        facs_by_id = {fac["id"]: fac for fac in snap["facilities"]}
        for transfer in snap["transfers"]:
            if any(line["cold"] for line in transfer["lines"]):
                self.assertTrue(facs_by_id[transfer["to"]]["cold_chain"])


class SecurityHeaderAndCsrfApiTests(_HttpTestCase):
    def test_security_headers_and_csrf_block(self) -> None:
        _, _, headers = self.request_json("GET", "/")
        self.assertEqual(headers.get("X-Frame-Options"), "DENY")
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertIn("default-src 'self'", headers.get("Content-Security-Policy", ""))

        status, _, _ = self.request_json(
            "POST",
            "/api/advance",
            {"days": 1},
            extra_headers={"Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(status, 403)


if __name__ == "__main__":
    unittest.main()