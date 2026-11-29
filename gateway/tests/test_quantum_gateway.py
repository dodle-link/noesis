import http.client
import os
import sys
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src", "compute"))
sys.path.insert(0, os.path.join(os.path.dirname(ROOT), "core"))

import quantum_gateway as qg  # noqa: E402
from model.me import QuantumProvider, QuantumProviderError, AIEngine  # noqa: E402

BELL = {
    "qubits": 2,
    "gates": [{"gate": "h", "qubits": [0]}, {"gate": "cx", "qubits": [0, 1]}],
    "shots": 200,
    "seed": 7,
}


class SimulatorTests(unittest.TestCase):
    def counts(self, inputs):
        qubits, gates, shots, seed = qg.validate_circuit(inputs)
        return qg.sample_counts(qg.simulate(qubits, gates), qubits, shots, seed)

    def test_bell_state_only_yields_correlated_outcomes(self):
        counts = self.counts(BELL)
        self.assertEqual(set(counts), {"00", "11"})
        self.assertEqual(sum(counts.values()), 200)

    def test_x_gate_flips_selected_qubit_with_qubit_zero_rightmost(self):
        counts = self.counts({"qubits": 3, "gates": [{"gate": "x", "qubits": [0]}], "shots": 5})
        self.assertEqual(counts, {"001": 5})

    def test_rotation_swap_and_cz(self):
        flipped = self.counts(
            {"qubits": 2, "gates": [{"gate": "rx", "qubits": [0], "angle": 3.141592653589793},
                                    {"gate": "swap", "qubits": [0, 1]}], "shots": 4}
        )
        self.assertEqual(flipped, {"10": 4})
        phase = qg.simulate(2, [("x", (0,), 0.0), ("x", (1,), 0.0), ("cz", (0, 1), 0.0)])
        self.assertAlmostEqual(phase[3].real, -1.0)

    def test_seed_makes_sampling_deterministic(self):
        self.assertEqual(self.counts(BELL), self.counts(BELL))

    def test_validation_rejects_bad_circuits(self):
        bad = (
            {**BELL, "qubits": qg.MAX_QUBITS + 1},
            {**BELL, "shots": 0},
            {**BELL, "shots": True},
            {**BELL, "gates": [{"gate": "cx", "qubits": [0, 0]}]},
            {**BELL, "gates": [{"gate": "h", "qubits": [5]}]},
            {**BELL, "gates": [{"gate": "rx", "qubits": [0]}]},
            {**BELL, "gates": [{"gate": "rx", "qubits": [0], "angle": float("inf")}]},
            {**BELL, "gates": [{"gate": "h", "qubits": [0], "angle": 1}]},
            {**BELL, "gates": [{"gate": "bogus", "qubits": [0]}]},
            {**BELL, "extra": 1},
        )
        for inputs in bad:
            with self.subTest(inputs=inputs), self.assertRaises(qg.GatewayError):
                qg.validate_circuit(inputs)


class BackendTests(unittest.TestCase):
    def test_unknown_backend_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "backend must be one of"):
            qg.QuantumGateway(lambda _: True, backend="hardware")

    def test_qiskit_backend_matches_reference_or_reports_missing_dependency(self):
        try:
            import qiskit_aer  # noqa: F401
        except ImportError:
            with self.assertRaisesRegex(ValueError, "Install qiskit"):
                qg.QuantumGateway(lambda _: True, backend="qiskit-aer")
            return
        gateway = qg.QuantumGateway(lambda _: True, backend="qiskit-aer")
        try:
            result, provenance = gateway._execute(BELL)
        finally:
            gateway.close()
        self.assertEqual(set(result["counts"]), {"00", "11"})
        self.assertEqual(provenance["method"], "qiskit-aer")


class GatewayServerTests(unittest.TestCase):
    API_KEY = "test-key"

    @classmethod
    def setUpClass(cls):
        cls.gateway = qg.QuantumGateway({"ok-1", "ok-2"}.__contains__, api_key=cls.API_KEY)
        cls.server = qg.create_server(cls.gateway, "127.0.0.1", 0)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.gateway.close()

    def provider(self, **kwargs):
        kwargs.setdefault("operation_schemas", {"sample-circuit": qg.SAMPLE_CIRCUIT_SCHEMA})
        return QuantumProvider(
            f"{self.base}/compute", api_key=kwargs.pop("api_key", self.API_KEY),
            jobs_endpoint=f"{self.base}/jobs", **kwargs
        )

    def test_provider_runs_circuit_end_to_end(self):
        result = self.provider().compute(
            {"operation": "sample-circuit", "inputs": BELL}, approval_id="ok-1"
        )
        self.assertEqual(result["provider"], qg.PLATFORM)
        self.assertEqual(set(result["result"]["counts"]), {"00", "11"})
        self.assertIn("completed_at", result["provenance"])

    def test_engine_compute_quantum_uses_the_gateway(self):
        result = AIEngine().compute_quantum(
            {"operation": "sample-circuit", "inputs": BELL}, self.provider(), approval_id="ok-1"
        )
        self.assertEqual(result["result"]["shots"], 200)

    def test_unknown_approval_and_bad_key_are_rejected(self):
        task = {"operation": "sample-circuit", "inputs": BELL}
        with self.assertRaisesRegex(QuantumProviderError, "HTTP 403"):
            self.provider().compute(task, approval_id="nope")
        with self.assertRaisesRegex(QuantumProviderError, "HTTP 401"):
            self.provider(api_key="wrong").compute(task, approval_id="ok-1")

    def test_async_job_lifecycle_and_idempotency(self):
        provider = self.provider()
        task = {"operation": "sample-circuit", "inputs": BELL}
        first = provider.submit_task(task, approval_id="ok-1", idempotency_key="key-1")
        again = provider.submit_task(task, approval_id="ok-1", idempotency_key="key-1")
        self.assertEqual(first["job"]["id"], again["job"]["id"])
        with self.assertRaisesRegex(QuantumProviderError, "HTTP 409"):
            provider.submit_task(
                {"operation": "sample-circuit", "inputs": {**BELL, "shots": 5}},
                approval_id="ok-1", idempotency_key="key-1",
            )
        job_id = first["job"]["id"]
        for _ in range(100):
            job = provider.get_job(job_id)["job"]
            if job["status"] == "succeeded":
                break
            time.sleep(0.05)
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(sum(job["result"]["counts"].values()), 200)

    def test_cancel_marks_job_and_unknown_job_is_404(self):
        provider = self.provider()
        gate = threading.Event()
        original = self.gateway._execute
        self.gateway._execute = lambda inputs, cancelled=None: (gate.wait(5), original(inputs, cancelled))[1]
        try:
            submitted = provider.submit_task(
                {"operation": "sample-circuit", "inputs": BELL}, approval_id="ok-2", idempotency_key="key-cancel"
            )
            cancelled = provider.cancel_job(
                submitted["job"]["id"], approval_id="ok-2", idempotency_key="cancel-1"
            )
            self.assertEqual(cancelled["job"]["status"], "cancelled")
            gate.set()
            time.sleep(0.2)
            self.assertEqual(provider.get_job(submitted["job"]["id"])["job"]["status"], "cancelled")
        finally:
            gate.set()
            self.gateway._execute = original
        with self.assertRaisesRegex(QuantumProviderError, "HTTP 404"):
            provider.get_job("missing")

    def test_oversized_and_malformed_bodies_are_rejected(self):
        port = self.server.server_address[1]
        for body, length, status in ((b"{", 1, 400), (b"", qg.MAX_BODY_SIZE + 1, 413)):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            connection.putrequest("POST", "/compute")
            connection.putheader("Authorization", f"Bearer {self.API_KEY}")
            connection.putheader("Content-Length", str(length))
            connection.endheaders(body)
            with self.subTest(status=status):
                self.assertEqual(connection.getresponse().status, status)
            connection.close()


if __name__ == "__main__":
    unittest.main()
