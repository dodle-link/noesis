import os
import sys
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src", "compute"))
sys.path.insert(0, os.path.join(os.path.dirname(ROOT), "core"))

import bio_gateway as bg  # noqa: E402
import compute_gateway as cg  # noqa: E402
from model.me import AIEngine, BiocomputationProvider, BiocomputationProviderError  # noqa: E402

TASK_INPUTS = {"steps": 4000, "dt": 0.01}


class SimulationTests(unittest.TestCase):
    def test_repressilator_oscillates_and_is_deterministic(self):
        params = bg.validate_circuit({"steps": 20000, "dt": 0.01})
        times, samples = bg.simulate_repressilator(*params)
        again = bg.simulate_repressilator(*params)[1]
        self.assertEqual(samples, again)
        self.assertEqual(len(times), len(samples))
        self.assertLessEqual(len(samples), bg.MAX_SAMPLES + 1)
        first_protein = [row[0] for row in samples[len(samples) // 2:]]
        self.assertGreater(max(first_protein) - min(first_protein), 1.0)

    def test_validation_rejects_bad_inputs(self):
        bad = (
            {},
            {"steps": 0, "dt": 0.01},
            {"steps": True, "dt": 0.01},
            {"steps": 10, "dt": 1},
            {"steps": 10, "dt": float("nan")},
            {"steps": 10, "dt": 0.01, "initial": [1, 2]},
            {"steps": 10, "dt": 0.01, "hill": 50},
            {"steps": 10, "dt": 0.01, "extra": 1},
        )
        for inputs in bad:
            with self.subTest(inputs=inputs), self.assertRaises(cg.GatewayError):
                bg.validate_circuit(inputs)

    def test_unstable_parameters_are_reported_not_crashed(self):
        for hill in (10.0, 2.5):
            params = (5000, 0.1, 1000.0, 100.0, hill, [1000.0, 0.0, 0.0])
            with self.subTest(hill=hill), self.assertRaises(cg.GatewayError) as caught:
                bg.simulate_repressilator(*params)
            self.assertEqual(caught.exception.status, 422)


class BiocomputeServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gateway = bg.BiocomputeGateway({"ok-1"}.__contains__, api_key="bio-key")
        cls.server = cg.create_server(cls.gateway, "127.0.0.1", 0)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.gateway.close()

    def provider(self):
        return BiocomputationProvider(
            f"{self.base}/compute",
            api_key="bio-key",
            jobs_endpoint=f"{self.base}/jobs",
            operation_schemas={"simulate-gene-circuit": bg.SIMULATE_GENE_CIRCUIT_SCHEMA},
        )

    def test_engine_runs_simulation_end_to_end(self):
        result = AIEngine().compute_biological(
            {"operation": "simulate-gene-circuit", "inputs": TASK_INPUTS}, self.provider(), approval_id="ok-1"
        )
        self.assertEqual(result["provider"], bg.PLATFORM)
        self.assertEqual(len(result["result"]["final"]), 3)
        self.assertIn("in-silico", result["provenance"]["quality_control"])

    def test_approval_is_enforced(self):
        with self.assertRaisesRegex(BiocomputationProviderError, "HTTP 403"):
            self.provider().compute(
                {"operation": "simulate-gene-circuit", "inputs": TASK_INPUTS}, approval_id="nope"
            )

    def test_async_job_completes(self):
        provider = self.provider()
        submitted = provider.submit_task(
            {"operation": "simulate-gene-circuit", "inputs": TASK_INPUTS},
            approval_id="ok-1",
            idempotency_key="bio-1",
        )
        for _ in range(100):
            job = provider.get_job(submitted["job"]["id"])["job"]
            if job["status"] == "succeeded":
                break
            time.sleep(0.05)
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(job["provenance"]["method"], "repressilator-euler")


if __name__ == "__main__":
    unittest.main()
