import io
import json
import sys
import unittest
import urllib.error
from unittest.mock import patch

from model_test_support import ModelTestCase


class ProviderTests(ModelTestCase):
    def test_openai_provider_extracts_generated_reply(self):
        response = io.BytesIO(
            json.dumps({"choices": [{"message": {"content": "Hello from GPT"}}]}).encode()
        )
        provider = self.model_module.LLMProvider("openai", api_key="test-key")

        with patch("urllib.request.urlopen", return_value=response) as urlopen:
            reply = provider.generate("hello", {"energy": 72}, [])

        self.assertEqual(reply, "Hello from GPT")
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.openai.com/v1/chat/completions")
        self.assertEqual(json.loads(request.data)["messages"][1]["role"], "user")

    def test_provider_limits_context_to_five_recent_memories(self):
        response = io.BytesIO(
            json.dumps({"choices": [{"message": {"content": "Hello"}}]}).encode()
        )
        provider = self.model_module.LLMProvider("openai-compatible")
        memories = [{"index": index} for index in range(8)]

        with patch("urllib.request.urlopen", return_value=response) as urlopen:
            provider.generate("hello", {}, memories)

        request_payload = json.loads(urlopen.call_args.args[0].data)
        context = json.loads(request_payload["messages"][1]["content"])
        self.assertEqual(context["recent_memory"], memories[-5:])

    def test_llm_provider_rejects_invalid_timeouts(self):
        for timeout in (0, -1, float("inf"), float("nan"), True, "30"):
            with self.subTest(timeout=timeout), self.assertRaisesRegex(ValueError, "positive finite"):
                self.model_module.LLMProvider(
                    "openai-compatible", timeout=timeout
                )

    def test_llm_retries_are_opt_in_bounded_and_respect_retry_after(self):
        for retries in (-1, 3, True, 1.5):
            with self.assertRaisesRegex(ValueError, "max_retries"):
                self.model_module.LLMProvider("openai-compatible", max_retries=retries)
        response = io.BytesIO(json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode())
        transient = self.model_module.LLMProvider("openai-compatible", max_retries=1)
        error = urllib.error.HTTPError("http://localhost", 429, "private", {"Retry-After": "1"}, None)
        with patch("urllib.request.urlopen", side_effect=[error, response]) as urlopen, patch("model.model_providers.time.sleep") as sleep:
            self.assertEqual(transient.generate("hello", {}, []), "ok")
            self.assertEqual(urlopen.call_count, 2)
            sleep.assert_called_once_with(1.0)
        for status, headers in ((400, {}), (503, {"Retry-After": "10"}), (429, {"Retry-After": "invalid"}), (429, {"Retry-After": "nan"}), (429, {"Retry-After": "-1"})):
            error = urllib.error.HTTPError("http://localhost", status, "private", headers, None)
            with patch("urllib.request.urlopen", side_effect=error) as urlopen, patch("model.model_providers.time.sleep") as sleep:
                with self.assertRaises(self.model_module.LLMProviderError):
                    transient.generate("hello", {}, [])
                self.assertEqual(urlopen.call_count, 1)
                sleep.assert_not_called()
        error = urllib.error.HTTPError("http://localhost", 429, "private", {}, None)
        with patch("urllib.request.urlopen", side_effect=error) as urlopen:
            with self.assertRaises(self.model_module.LLMProviderError):
                self.model_module.LLMProvider("openai-compatible").generate("hello", {}, [])
            self.assertEqual(urlopen.call_count, 1)

    def test_llm_provider_bounds_and_validates_http_payloads(self):
        provider = self.model_module.LLMProvider(
            "openai-compatible", base_url="http://localhost:11434/v1"
        )
        provider.MAX_PAYLOAD_SIZE = 1024

        with patch("urllib.request.urlopen") as urlopen:
            with self.assertRaisesRegex(
                self.model_module.LLMProviderError, "request payload exceeds"
            ):
                provider.generate("x" * 2048, {}, [])
            urlopen.assert_not_called()

        oversized_response = io.BytesIO(b"{" + b" " * 1024)
        with patch("urllib.request.urlopen", return_value=oversized_response), self.assertRaisesRegex(
            self.model_module.LLMProviderError, "response exceeds"
        ):
            provider.generate("hello", {}, [])

        invalid_content_type = io.BytesIO(b"{}")
        invalid_content_type.headers = {"Content-Type": "text/plain"}
        with patch("urllib.request.urlopen", return_value=invalid_content_type), self.assertRaisesRegex(
            self.model_module.LLMProviderError, "JSON content type"
        ):
            provider.generate("hello", {}, [])

        with patch("urllib.request.urlopen", return_value=io.BytesIO(b"{")), self.assertRaisesRegex(
            self.model_module.LLMProviderError, "invalid JSON"
        ):
            provider.generate("hello", {}, [])

    def test_biocomputation_provider_posts_versioned_task_and_returns_result(self):
        response_body = {
            "protocol": "noesis-biocompute/v1",
            "result": {"value": 1},
            "provider": "lab-adapter",
            "run_id": "run-123",
        }
        response = io.BytesIO(json.dumps(response_body).encode())
        provider = self._biocomputation_provider(
            "https://bio.example.test/compute", api_key="test-key"
        )

        with patch("urllib.request.build_opener") as build_opener:
            build_opener.return_value.open.return_value = response
            result = provider.compute(
                {"operation": "example", "inputs": {"x": 1}},
                approval_id="approval-123",
            )

        request = build_opener.return_value.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://bio.example.test/compute")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-key")
        self.assertEqual(
            json.loads(request.data),
            {
                "protocol": "noesis-biocompute/v1",
                "task": {"operation": "example", "inputs": {"x": 1}},
                "approval_id": "approval-123",
            },
        )
        self.assertEqual(result, response_body)

    def test_biocomputation_provider_requires_secure_remote_endpoint(self):
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            self.model_module.BiocomputationProvider("http://bio.example.test/compute")
        self.assertEqual(
            self.model_module.BiocomputationProvider(
                "http://localhost:9000/compute"
            ).endpoint,
            "http://localhost:9000/compute",
        )

    def test_biocomputation_provider_rejects_mismatched_response_protocol(self):
        response = io.BytesIO(
            json.dumps({"protocol": "other/v1", "result": True}).encode()
        )
        provider = self._biocomputation_provider(
            "https://bio.example.test/compute"
        )

        with patch("urllib.request.build_opener") as build_opener:
            build_opener.return_value.open.return_value = response
            with self.assertRaisesRegex(
                self.model_module.BiocomputationProviderError, "noesis-biocompute/v1"
            ):
                provider.compute({"operation": "example"}, approval_id="approval-123")

    def test_biocomputation_provider_validates_task_shape(self):
        provider = self._biocomputation_provider(
            "https://bio.example.test/compute"
        )

        for task, message in (
            ({"operation": " "}, "non-empty operation"),
            ({"operation": "example", "inputs": []}, "inputs must be a JSON object"),
        ):
            with self.subTest(task=task), self.assertRaisesRegex(ValueError, message):
                provider.compute(task, approval_id="approval-123")

    def test_biocomputation_provider_validates_response_metadata(self):
        response = io.BytesIO(
            json.dumps(
                {
                    "protocol": "noesis-biocompute/v1",
                    "result": True,
                    "run_id": 123,
                }
            ).encode()
        )
        provider = self._biocomputation_provider(
            "https://bio.example.test/compute"
        )

        with patch("urllib.request.build_opener") as build_opener:
            build_opener.return_value.open.return_value = response
            with self.assertRaisesRegex(
                self.model_module.BiocomputationProviderError,
                "run_id.*must be a string",
            ):
                provider.compute({"operation": "example"}, approval_id="approval-123")

    def test_biocomputation_provider_rejects_malformed_or_credentialed_endpoints(self):
        for endpoint in (
            "https://bio.example.test:invalid/compute",
            "https://user:secret@bio.example.test/compute",
            "https://bio.example.test/compute#fragment",
            "https://bio.example.test/compute#",
            "https://bad host/compute",
            "https://[::1/compute",
        ):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                self.model_module.BiocomputationProvider(endpoint)

    def test_biocomputation_provider_requires_positive_finite_timeout(self):
        for timeout in (0, -1, float("inf"), float("nan"), True, "30", 10**10000):
            with self.subTest(timeout_type=type(timeout).__name__), self.assertRaisesRegex(
                ValueError, "timeout must be a positive finite number"
            ):
                self.model_module.BiocomputationProvider(
                    "https://bio.example.test/compute", timeout=timeout
                )

    def test_biocomputation_provider_follows_only_same_origin_redirects(self):
        provider_module = sys.modules["model.model_providers"]
        handler = provider_module._SameOriginRedirectHandler(
            "https://bio.example.test/compute"
        )
        request = provider_module.urllib.request.Request(
            "https://bio.example.test/compute"
        )
        redirect_args = (request, io.BytesIO(), 307, "Temporary Redirect", {})

        same_origin = handler.redirect_request(
            *redirect_args, "https://bio.example.test/v2/compute"
        )
        other_host = handler.redirect_request(
            *redirect_args, "https://other.example.test/compute"
        )
        downgrade = handler.redirect_request(
            *redirect_args, "http://bio.example.test/compute"
        )

        self.assertIsNotNone(same_origin)
        self.assertIsNone(other_host)
        self.assertIsNone(downgrade)

    def test_biocomputation_provider_rejects_non_json_content_type(self):
        response = io.BytesIO(
            json.dumps(
                {"protocol": "noesis-biocompute/v1", "result": True}
            ).encode()
        )
        response.headers = {"Content-Type": "text/plain"}
        provider = self._biocomputation_provider(
            "https://bio.example.test/compute"
        )

        with patch("urllib.request.build_opener") as build_opener:
            build_opener.return_value.open.return_value = response
            with self.assertRaisesRegex(
                self.model_module.BiocomputationProviderError, "JSON content type"
            ):
                provider.compute({"operation": "example"}, approval_id="approval-123")

    def test_biocomputation_provider_rejects_nonstandard_json_constants(self):
        response = io.BytesIO(
            b'{"protocol":"noesis-biocompute/v1","result":NaN}'
        )
        provider = self._biocomputation_provider(
            "https://bio.example.test/compute"
        )

        with patch("urllib.request.build_opener") as build_opener:
            build_opener.return_value.open.return_value = response
            with self.assertRaisesRegex(
                self.model_module.BiocomputationProviderError, "invalid JSON"
            ):
                provider.compute({"operation": "example"}, approval_id="approval-123")

    def test_biocomputation_provider_sanitizes_transport_errors_without_retrying(self):
        provider = self._biocomputation_provider(
            "https://bio.example.test/private-path?token=secret"
        )

        with patch("urllib.request.build_opener") as build_opener:
            build_opener.return_value.open.side_effect = OSError(
                "failed for https://bio.example.test/private-path?token=secret"
            )
            with self.assertRaisesRegex(
                self.model_module.BiocomputationProviderError,
                r"request failed \(OSError\)",
            ) as error:
                provider.compute({"operation": "example"}, approval_id="approval-123")

        self.assertNotIn("secret", str(error.exception))
        build_opener.return_value.open.assert_called_once()

    def test_biocomputation_provider_rejects_non_finite_task_values(self):
        provider = self._biocomputation_provider(
            "https://bio.example.test/compute"
        )

        with self.assertRaisesRegex(ValueError, "finite JSON values"):
            provider.compute(
                {"operation": "example", "inputs": {"value": float("nan")}},
                approval_id="approval-123",
            )

    def test_biocomputation_provider_enforces_payload_size_limits(self):
        provider = self._biocomputation_provider(
            "https://bio.example.test/compute"
        )
        oversized_task = {
            "operation": "example",
            "inputs": {"value": "x" * provider.MAX_PAYLOAD_SIZE},
        }

        with self.assertRaisesRegex(ValueError, "1 MiB payload limit"):
            provider.compute(oversized_task, approval_id="approval-123")

        response = io.BytesIO(b"x" * (provider.MAX_PAYLOAD_SIZE + 1))
        with patch("urllib.request.build_opener") as build_opener:
            build_opener.return_value.open.return_value = response
            with self.assertRaisesRegex(
                self.model_module.BiocomputationProviderError,
                "response exceeds the 1 MiB limit",
            ):
                provider.compute({"operation": "example"}, approval_id="approval-123")

    def test_biocomputation_provider_handles_timeouts_without_retrying(self):
        provider = self._biocomputation_provider(
            "https://bio.example.test/compute"
        )

        with patch("urllib.request.build_opener") as build_opener:
            build_opener.return_value.open.side_effect = TimeoutError("timed out")
            with self.assertRaisesRegex(
                self.model_module.BiocomputationProviderError,
                r"request failed \(TimeoutError\)",
            ):
                provider.compute({"operation": "example"}, approval_id="approval-123")

        build_opener.return_value.open.assert_called_once()

    def test_engine_submits_biocomputation_task_without_mutating_model(self):
        class FakeProvider:
            def compute(self, task, *, approval_id, idempotency_key=None):
                self.task = task
                self.approval_id = approval_id
                return {"protocol": "fake", "result": 7}

        provider = FakeProvider()
        engine = self.model_module.AIEngine()
        initial_cycle = engine.get_state()["cycle"]
        task = {"operation": "example", "inputs": {"x": 3}}

        result = engine.compute_biological(
            task, provider, approval_id="approval-123"
        )

        self.assertEqual(provider.task, task)
        self.assertEqual(provider.approval_id, "approval-123")
        self.assertEqual(result["result"], 7)
        self.assertEqual(engine.get_state()["cycle"], initial_cycle)

    def test_biocomputation_provider_enforces_operation_input_schema(self):
        provider = self._biocomputation_provider(
            operation_schemas={
                "example": {
                    "type": "object",
                    "properties": {"count": {"type": "integer", "minimum": 1}},
                    "required": ["count"],
                    "additionalProperties": False,
                }
            }
        )

        for task in (
            {"operation": "unknown", "inputs": {"count": 1}},
            {"operation": "example", "inputs": {}},
            {"operation": "example", "inputs": {"count": True}},
            {"operation": "example", "inputs": {"count": 1, "extra": 2}},
        ):
            with self.subTest(task=task), self.assertRaises(ValueError):
                provider.compute(task, approval_id="approval-123")

    def test_biocomputation_provider_requires_approval_and_async_idempotency(self):
        provider = self._biocomputation_provider(
            jobs_endpoint="https://bio.example.test/jobs"
        )

        with self.assertRaisesRegex(ValueError, "approval ID"):
            provider.compute({"operation": "example"}, approval_id=" ")
        with self.assertRaisesRegex(ValueError, "idempotency key"):
            provider.submit_task(
                {"operation": "example"},
                approval_id="approval-123",
                idempotency_key="",
            )

    def test_biocomputation_provider_submits_reads_and_cancels_async_jobs(self):
        responses = [
            {"job": {"id": "job-123", "status": "queued"}},
            {"job": {"id": "job-123", "status": "running"}},
            {"job": {"id": "job-123", "status": "cancelled"}},
        ]
        response_streams = [
            io.BytesIO(
                json.dumps({"protocol": "noesis-biocompute/v1", **body}).encode()
            )
            for body in responses
        ]
        provider = self._biocomputation_provider(
            jobs_endpoint="https://bio.example.test/jobs"
        )

        with patch("urllib.request.build_opener") as build_opener:
            build_opener.return_value.open.side_effect = response_streams
            submitted = provider.submit_task(
                {"operation": "example"},
                approval_id="approval-123",
                idempotency_key="request-123",
            )
            job = provider.get_job("job/123")
            cancelled = provider.cancel_job(
                "job-123",
                approval_id="approval-123",
                idempotency_key="cancel-123",
            )

        requests = [call.args[0] for call in build_opener.return_value.open.call_args_list]
        self.assertEqual(submitted["job"]["status"], "queued")
        self.assertEqual(job["job"]["status"], "running")
        self.assertEqual(cancelled["job"]["status"], "cancelled")
        self.assertEqual(requests[0].get_header("Idempotency-key"), "request-123")
        self.assertEqual(requests[1].full_url, "https://bio.example.test/jobs/job%2F123")
        self.assertEqual(requests[1].get_method(), "GET")
        self.assertEqual(requests[2].full_url, "https://bio.example.test/jobs/job-123/cancel")
        self.assertEqual(requests[2].get_method(), "POST")
        self.assertEqual(requests[2].get_header("Idempotency-key"), "cancel-123")

    def test_quantum_provider_posts_versioned_task_and_returns_result(self):
        response_body = {
            "protocol": "noesis-quantum/v1",
            "result": {"counts": {"00": 512, "11": 512}},
            "run_id": "run-1",
        }
        provider = self._quantum_provider(api_key="test-key")

        with patch("urllib.request.build_opener") as build_opener:
            build_opener.return_value.open.return_value = io.BytesIO(
                json.dumps(response_body).encode()
            )
            result = provider.compute(
                {"operation": "sample-circuit", "inputs": {"shots": 1024}},
                approval_id="approval-123",
            )

        request = build_opener.return_value.open.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer test-key")
        self.assertEqual(json.loads(request.data)["protocol"], "noesis-quantum/v1")
        self.assertEqual(result, response_body)

    def test_quantum_provider_rejects_biocompute_protocol_and_uses_own_error(self):
        response = io.BytesIO(
            json.dumps({"protocol": "noesis-biocompute/v1", "result": 1}).encode()
        )
        provider = self._quantum_provider()

        with patch("urllib.request.build_opener") as build_opener:
            build_opener.return_value.open.return_value = response
            with self.assertRaisesRegex(
                self.model_module.QuantumProviderError, "noesis-quantum/v1"
            ):
                provider.compute({"operation": "sample-circuit"}, approval_id="approval-123")

    def test_quantum_provider_enforces_schema_and_labels_errors(self):
        provider = self._quantum_provider(
            operation_schemas={
                "sample-circuit": {
                    "type": "object",
                    "properties": {"shots": {"type": "integer", "minimum": 1, "maximum": 4096}},
                    "required": ["shots"],
                    "additionalProperties": False,
                }
            }
        )

        for task, message in (
            ({"operation": "other", "inputs": {}}, "Quantum operation is not enabled"),
            ({"operation": "sample-circuit", "inputs": {}}, "Quantum input 'inputs' is missing"),
            ({"operation": "sample-circuit", "inputs": {"shots": 10**6}}, "Quantum input 'inputs.shots' exceeds"),
        ):
            with self.subTest(task=task), self.assertRaisesRegex(ValueError, message):
                provider.compute(task, approval_id="approval-123")

    def test_quantum_provider_requires_https_and_reads_quantum_environment(self):
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            self.model_module.QuantumProvider("http://quantum.example.test/compute")
        with patch.dict(
            "os.environ",
            {
                "NOESIS_QUANTUM_URL": "https://quantum.example.test/compute",
                "NOESIS_QUANTUM_API_KEY": "env-key",
            },
        ):
            provider = self.model_module.QuantumProvider()
        self.assertEqual(provider.endpoint, "https://quantum.example.test/compute")
        self.assertEqual(provider.api_key, "env-key")
        with patch.dict("os.environ", {}, clear=True), self.assertRaisesRegex(
            ValueError, "NOESIS_QUANTUM_URL"
        ):
            self.model_module.QuantumProvider()

    def test_quantum_provider_submits_and_polls_async_jobs(self):
        streams = [
            io.BytesIO(json.dumps({"protocol": "noesis-quantum/v1", "job": job}).encode())
            for job in (
                {"id": "q-1", "status": "queued"},
                {"id": "q-1", "status": "succeeded", "result": {"counts": {"0": 1}}},
            )
        ]
        provider = self._quantum_provider(jobs_endpoint="https://quantum.example.test/jobs")

        with patch("urllib.request.build_opener") as build_opener:
            build_opener.return_value.open.side_effect = streams
            submitted = provider.submit_task(
                {"operation": "sample-circuit"},
                approval_id="approval-123",
                idempotency_key="request-1",
            )
            finished = provider.get_job("q-1")

        self.assertEqual(submitted["job"]["status"], "queued")
        self.assertEqual(finished["job"]["result"], {"counts": {"0": 1}})
        with self.assertRaisesRegex(ValueError, "NOESIS_QUANTUM_JOBS_URL"):
            self._quantum_provider().get_job("q-1")

    def test_engine_submits_quantum_task_without_mutating_model(self):
        class FakeProvider:
            def compute(self, task, *, approval_id, idempotency_key=None):
                self.task = task
                self.approval_id = approval_id
                return {"protocol": "fake", "result": 3}

        provider = FakeProvider()
        engine = self.model_module.AIEngine()
        initial_cycle = engine.get_state()["cycle"]
        task = {"operation": "sample-circuit", "inputs": {"shots": 8}}

        result = engine.compute_quantum(task, provider, approval_id="approval-123")

        self.assertEqual(provider.task, task)
        self.assertEqual(provider.approval_id, "approval-123")
        self.assertEqual(result["result"], 3)
        self.assertEqual(engine.get_state()["cycle"], initial_cycle)
        with self.assertRaisesRegex(ValueError, "approval ID"):
            engine.compute_quantum(task, provider, approval_id=" ")

    def test_compute_proposals_need_approval_and_survive_provider_failure(self):
        events = []

        class FlakyProvider:
            calls = 0

            def compute(self, task, *, approval_id, idempotency_key=None):
                FlakyProvider.calls += 1
                if FlakyProvider.calls == 1:
                    raise RuntimeError("provider down")
                return {"protocol": "fake", "result": task["inputs"]["x"]}

        engine = self.model_module.AIEngine(event_callback=events.append)
        task = {"operation": "sample-circuit", "inputs": {"x": 5}}
        proposal = engine.propose_compute("quantum", task, reason="explore entanglement")
        task["inputs"]["x"] = 99

        self.assertEqual(engine.get_proposals()[0]["task"]["inputs"]["x"], 5)
        self.assertEqual(proposal["reason"], "explore entanglement")
        with self.assertRaisesRegex(ValueError, "approval ID"):
            engine.run_proposal(proposal["id"], FlakyProvider(), approval_id=" ")
        self.assertEqual(FlakyProvider.calls, 0)
        with self.assertRaises(RuntimeError):
            engine.run_proposal(proposal["id"], FlakyProvider(), approval_id="approval-1")
        self.assertEqual(len(engine.get_proposals()), 1)
        result = engine.run_proposal(proposal["id"], FlakyProvider(), approval_id="approval-1")
        self.assertEqual(result["result"], 5)
        self.assertEqual(engine.get_proposals(), [])
        self.assertEqual([event["outcome"] for event in events], ["queued", "executed"])
        self.assertNotIn("task", events[0])
        with self.assertRaisesRegex(ValueError, "Unknown"):
            engine.run_proposal(proposal["id"], FlakyProvider(), approval_id="approval-1")

    def test_compute_proposals_validate_kind_task_and_queue_size(self):
        engine = self.model_module.AIEngine()
        for kind, task in (("chemical", {}), ("quantum", []), ("quantum", None)):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                engine.propose_compute(kind, task)
        with self.assertRaises(ValueError):
            engine.propose_compute("quantum", {}, reason=5)
        for _ in range(20):
            engine.propose_compute("biological", {"operation": "x"})
        with self.assertRaisesRegex(ValueError, "Too many"):
            engine.propose_compute("biological", {"operation": "x"})
        first = engine.get_proposals()[0]["id"]
        engine.discard_proposal(first)
        self.assertEqual(len(engine.get_proposals()), 19)
        with self.assertRaisesRegex(ValueError, "Unknown"):
            engine.discard_proposal(first)

    def test_proposals_are_not_saved_in_the_exported_model(self):
        engine = self.model_module.AIEngine()
        engine.propose_compute("quantum", {"operation": "sample-circuit"})
        restored = self.model_module.AIEngine.import_model(engine.export_model())
        self.assertEqual(restored.get_proposals(), [])

    def test_gemini_provider_extracts_generated_reply(self):
        response = io.BytesIO(
            json.dumps(
                {"candidates": [{"content": {"parts": [{"text": "Hello from Gemini"}]}}]}
            ).encode()
        )
        provider = self.model_module.LLMProvider("gemini", api_key="test-key")

        with patch("urllib.request.urlopen", return_value=response) as urlopen:
            reply = provider.generate("hello", {"energy": 72}, [])

        self.assertEqual(reply, "Hello from Gemini")
        request = urlopen.call_args.args[0]
        self.assertIn(":generateContent", request.full_url)
        self.assertEqual(json.loads(request.data)["contents"][0]["role"], "user")

    def test_openai_compatible_provider_supports_local_endpoint_without_key(self):
        response = io.BytesIO(
            json.dumps({"choices": [{"message": {"content": "Hello locally"}}]}).encode()
        )
        provider = self.model_module.LLMProvider(
            "openai-compatible",
            model="qwen2.5",
            base_url="http://localhost:11434/v1/",
        )

        with patch("urllib.request.urlopen", return_value=response) as urlopen:
            reply = provider.generate("hello", {"energy": 72}, [])

        self.assertEqual(reply, "Hello locally")
        request = urlopen.call_args.args[0]
        self.assertEqual(
            request.full_url,
            "http://localhost:11434/v1/chat/completions",
        )
        self.assertNotIn("Authorization", request.headers)

    def test_provider_can_return_structured_analysis(self):
        generated = {
            "reply": "Hello from a local model",
            "analysis": {
                "observations": ["The user greeted the assistant."],
                "hypothesis": "A greeting is appropriate.",
                "confidence": 0.8,
            },
        }
        response = io.BytesIO(
            json.dumps(
                {"choices": [{"message": {"content": json.dumps(generated)}}]}
            ).encode()
        )
        provider = self.model_module.LLMProvider(
            "openai-compatible", base_url="http://localhost:11434/v1"
        )

        with patch("urllib.request.urlopen", return_value=response):
            result = provider.generate_with_analysis("hello", {}, [])

        self.assertEqual(result, generated)

    def test_engine_respond_generates_reply_and_runs_local_step(self):
        class FakeProvider:
            def generate(self, user_input, state, memories):
                self.context = (user_input, state, memories)
                return "Hello from provider"

        provider = FakeProvider()
        engine = self.model_module.AIEngine(provider=provider)

        result = engine.respond({"type": "user_input", "value": "hello"})

        self.assertEqual(result["reply"], "Hello from provider")
        self.assertEqual(engine.get_state()["cycle"], 1)
        self.assertEqual(provider.context[0]["value"], "hello")
        self.assertEqual(set(provider.context[1]), {"energy", "curiosity", "confidence", "stability"})
        self.assertEqual(provider.context[2], [])

    def test_engine_events_exclude_context_and_report_failures(self):
        events = []

        class FakeProvider:
            def generate(self, user_input, state, memories):
                if user_input["value"] == "fail secret":
                    raise RuntimeError("secret error")
                return "private reply"

        engine = self.model_module.AIEngine(provider=FakeProvider(), event_callback=events.append)
        engine.respond({"type": "user_input", "value": "private input"})
        self.assertEqual([event["event"] for event in events], ["provider", "decision"])
        self.assertEqual(events[0]["outcome"], "success")
        self.assertGreaterEqual(events[0]["duration_seconds"], 0)
        self.assertTrue(events[1]["success"])
        with self.assertRaises(RuntimeError):
            engine.respond({"type": "user_input", "value": "fail secret"})
        self.assertEqual(events[-1]["outcome"], "error")
        self.assertNotIn("secret", repr(events))
        self.assertNotIn("private", repr(events))
        self.assertEqual(engine.state["cycle"], 1)

        def broken_callback(event):
            raise RuntimeError("metrics unavailable")

        engine.event_callback = broken_callback
        engine.step(None)
        self.assertEqual(engine.state["cycle"], 2)

    def test_provider_context_filter_can_redact_without_mutating_engine(self):
        class FakeProvider:
            def generate(self, user_input, state, memories):
                self.context = (user_input, state, memories)
                return "ok"

        provider = FakeProvider()
        engine = self.model_module.AIEngine(provider=provider)
        engine.step({"type": "user_input", "value": "private memory"})
        user_input = {"type": "user_input", "value": "private memory"}

        def redact(context):
            context["user_input"]["value"] = "redacted"
            context["state"]["energy"] = 0
            context["memories"] = []
            return context

        result = engine.respond(user_input, context_filter=redact)
        self.assertEqual(provider.context[0]["value"], "redacted")
        self.assertEqual(provider.context[2], [])
        self.assertEqual(user_input["value"], "private memory")
        self.assertNotEqual(result["state"]["energy"], 0)
        with self.assertRaisesRegex(ValueError, "context_filter"):
            engine.respond(user_input, context_filter=lambda context: {})

    def test_engine_broadcasts_provider_analysis_without_using_it_as_action(self):
        analysis = {
            "observations": ["The user greeted the assistant."],
            "hypothesis": "A greeting is appropriate.",
            "confidence": 0.8,
        }

        class FakeProvider:
            def generate_with_analysis(self, user_input, state, memories):
                return {"reply": "Hello", "analysis": analysis}

        engine = self.model_module.AIEngine(provider=FakeProvider())
        result = engine.respond({"type": "user_input", "value": "hello"})

        self.assertEqual(result["reply"], "Hello")
        self.assertEqual(result["action"]["type"], "observe")
        self.assertEqual(result["workspace"]["providerAnalysis"], analysis)
        self.assertEqual(result["workspace"]["broadcast"]["providerAnalysis"], analysis)

    def test_workspace_retrieves_episodes_for_predictions_and_provider(self):
        class FakeProvider:
            def generate(self, user_input, state, memories):
                self.state = state
                self.memories = memories
                return "ok"

        provider = FakeProvider()
        engine = self.model_module.AIEngine(provider=provider)
        engine.step({"type": "user_input", "value": "shared topic"})
        result = engine.respond({"type": "user_input", "value": "shared topic"}, context_filter=lambda context: context)

        matches = result["workspace"]["memories"]
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["relevance"], 1)
        self.assertEqual(matches[0]["uncertainty"], 0)
        self.assertEqual(provider.memories[0], matches[0]["episode"])
        self.assertEqual(provider.state["workspace"]["memories"], matches)
        self.assertEqual(result["workspace"]["broadcast"]["memories"], matches)
        self.assertEqual(result["prediction"]["absoluteError"], 0)
        restored = self.model_module.AIEngine.import_model(engine.export_model())
        self.assertEqual(restored.get_state()["workspace"], result["workspace"])


if __name__ == "__main__":
    unittest.main()
