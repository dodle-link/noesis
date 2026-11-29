import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from model_test_support import ModelTestCase


class TrainingTests(ModelTestCase):
    def test_adam_mini_batch_training_generalizes_to_held_out_scenarios(self):
        with tempfile.TemporaryDirectory(prefix="action-adam-tests-") as directory:
            model = self.model_module.train_action_model(
                os.path.join(directory, "model.dodl"), sample_count=600, epochs=8, seed=5,
                batch_size=16, optimizer="adam",
            )
            for arguments in ({"batch_size": 0}, {"optimizer": "rmsprop"}):
                with self.assertRaises(ValueError):
                    self.model_module.train_action_model(os.path.join(directory, "bad.dodl"), **arguments)
        self.assertGreaterEqual(self.model_module.evaluate_action_model(model)["held_out"]["accuracy"], 0.85)

    def test_module_runs_as_package(self):
        core_directory = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        result = subprocess.run(
            [sys.executable, "-m", "model.me", "--help"], cwd=core_directory,
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--optimizer", result.stdout)

    def test_pixel_feature_layout_matches_browser_module(self):
        source_path = os.path.join(os.path.dirname(self.model_module.__file__), "pixel_model.mjs")
        with open(source_path, encoding="utf-8") as source:
            match = re.search(r"PIXEL_FEATURES = \[(.*?)\];", source.read(), re.S)
        self.assertIsNotNone(match)
        self.assertEqual(re.findall(r'"(\w+)"', match.group(1)), list(self.model_module.PIXEL_FEATURES))
        self.assertEqual(len(self.model_module.PIXEL_FEATURES), self.model_module.PIXEL_INPUT_SIZE)

    def test_outcome_training_reinforces_rewarded_actions_without_mutating_input(self):
        with tempfile.TemporaryDirectory(prefix="outcome-model-tests-") as directory:
            base = self.model_module.train_action_model(
                os.path.join(directory, "base.dodl"), sample_count=200, epochs=3, seed=3
            )
            before_weights = list(base["network"]["weights2"])
            state = {"energy": 50, "curiosity": 50, "confidence": 50}
            episodes = [
                {"action": "explore", "reward": 1.5, "previousState": state, "input": None}
                for _ in range(20)
            ] + [
                {"action": "observe", "reward": -0.2, "previousState": state, "input": None}
                for _ in range(20)
            ]
            inputs = self.model_module._action_policy_example(50, 50, 50)[0]
            labels = self.model_module.ACTION_LABELS
            before = self.model_module._network_from_model(base).probabilities(inputs)
            tuned, report = self.model_module.train_action_model_from_outcomes(
                base, episodes, path=os.path.join(directory, "tuned.dodl"), seed=5
            )
            after = self.model_module._network_from_model(tuned).probabilities(inputs)
            restored = self.model_module.load_model_file(os.path.join(directory, "tuned.dodl"))
            self.assertEqual(list(restored["network"]["weights2"]), list(tuned["network"]["weights2"]))
        self.assertEqual(list(base["network"]["weights2"]), before_weights)
        self.assertGreater(after[labels.index("explore")], before[labels.index("explore")])
        self.assertLess(after[labels.index("observe")], before[labels.index("observe")])
        self.assertEqual(tuned["network"]["trainingMethod"], "outcome-policy-gradient-v1")
        self.assertEqual(report["episodes"], 40)
        with self.assertRaisesRegex(ValueError, "No usable"):
            self.model_module.train_action_model_from_outcomes(base, [{"action": "explore"}])
        with self.assertRaisesRegex(ValueError, "trained action policy"):
            self.model_module.train_action_model_from_outcomes(self.model_module.create_model(), episodes)

    def test_action_training_generalizes_to_held_out_scenarios(self):
        with tempfile.TemporaryDirectory(prefix="action-accuracy-tests-") as directory:
            model = self.model_module.train_action_model(
                os.path.join(directory, "model.dodl"), sample_count=1200, epochs=12, seed=123
            )
        held_out = self.model_module.evaluate_action_model(model)["held_out"]
        self.assertGreaterEqual(held_out["accuracy"], 0.9)

    def test_action_model_training_is_repeatable_and_beats_observe_baseline(self):
        with tempfile.TemporaryDirectory(prefix="action-model-tests-") as directory:
            metrics_a = []
            model_a = self.model_module.train_action_model(
                os.path.join(directory, "first.dodl"),
                sample_count=400,
                epochs=10,
                seed=17,
                patience=5,
                metrics_callback=lambda epoch, result: metrics_a.append(result),
            )
            metrics_b = []
            model_b = self.model_module.train_action_model(
                os.path.join(directory, "second.dodl"),
                sample_count=400,
                epochs=10,
                seed=17,
                patience=5,
                metrics_callback=lambda epoch, result: metrics_b.append(result),
            )

        for key in ("weights1", "bias1", "weights2", "bias2"):
            self.assertEqual(list(model_a["network"][key]), list(model_b["network"][key]))
        for hidden_index in range(model_a["network"]["hiddenSize"]):
            start = hidden_index * model_a["network"]["inputSize"]
            self.assertTrue(
                all(
                    model_a["network"]["weights1"][start + input_index] == 0
                    for input_index in range(4, model_a["network"]["inputSize"])
                )
            )
        self.assertEqual(metrics_a, metrics_b)
        validation = {
            (tuple(inputs), label)
            for inputs, label in self.model_module._action_policy_validation_examples()
        }
        held_out_examples = self.model_module._action_policy_held_out_examples()
        held_out = {(tuple(inputs), label) for inputs, label in held_out_examples}
        self.assertFalse(validation & held_out)
        restored = self.model_module.deserialize_model(
            self.model_module.serialize_model(model_a)
        )
        self.assertTrue(restored["network"]["policyTrained"])
        metrics = self.model_module.evaluate_action_model(restored)
        self.assertTrue(metrics["policy_trained"])
        self.assertGreater(metrics["accuracy"], metrics["baseline_accuracy"])
        self.assertEqual(metrics["rule_baseline_accuracy"], 1.0)
        self.assertEqual(metrics["held_out"]["rule_baseline_accuracy"], 1.0)
        self.assertEqual(metrics["held_out"]["per_action_support"], {
            "rest": 40,
            "explore": 30,
            "learn": 12,
            "observe": 18,
        })
        self.assertEqual(set(metrics["held_out"]["per_action_accuracy"]), set(self.model_module.ACTION_LABELS))

    def test_training_does_not_replace_artifacts_if_serialization_fails(self):
        with tempfile.TemporaryDirectory(prefix="model-atomic-write-tests-") as directory:
            path = os.path.join(directory, "pixel.dodl")
            gguf_path = os.path.join(directory, "pixel.F32.gguf")
            with open(path, "wb") as model_file:
                model_file.write(b"previous dodl")
            with open(gguf_path, "wb") as model_file:
                model_file.write(b"previous gguf")

            with patch(
                "model.model_training.serialize_gguf_model",
                side_effect=ValueError("invalid gguf model"),
            ), self.assertRaisesRegex(ValueError, "invalid gguf model"):
                self.model_module.train_pixel_model(
                    path, sample_count=8, epochs=1, seed=123
                )

            with open(path, "rb") as model_file:
                self.assertEqual(model_file.read(), b"previous dodl")
            with open(gguf_path, "rb") as model_file:
                self.assertEqual(model_file.read(), b"previous gguf")

    def test_demonstration_training_and_held_out_scenarios(self):
        def episode(energy, text):
            return {
                "initial_state": {"energy": energy, "confidence": 50},
                "inputs": [{"type": "user_input", "value": text}, None],
                "actions": ["learn", "learn"],
                "objectives": {"confidence": {"min": 60}, "energy": {"min": 20}},
            }

        training = [episode(80, "training")]
        validation = [episode(75, "validation")]
        test = episode(70, "held out")
        test.pop("actions")
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "demonstrations.dodl")
            model, report = self.model_module.train_action_model_from_episodes(
                path, training, validation, test_scenarios=[test], epochs=3, seed=7
            )
            restored = self.model_module.load_model_file(path)
            with open(os.path.join(directory, "demonstrations.F32.gguf"), "rb") as model_file:
                gguf = model_file.read()
            self.assertEqual(restored["network"]["trainingMethod"], "demonstrations-v1")
            self.assertEqual(restored["network"]["featureSchema"], "action-context-v2")
            self.assertIn(b"demonstrations-v1", gguf)
            self.assertIn(b"action-context-v2", gguf)
            self.assertTrue(model["network"]["policyTrained"])
            self.assertEqual(set(report["test_scenarios"]), {"prediction", "policy", "rule_baseline"})
            self.assertIn("mean_prediction_error", report["test_scenarios"]["prediction"])
            self.assertEqual(report["test_comparison"]["policy"]["scenarios"], 1)
            self.assertEqual(report["test_comparison"]["policy"]["override_rate"], report["test_scenarios"]["policy"]["override_rate"])
            with self.assertRaisesRegex(ValueError, "distinct"):
                self.model_module.train_action_model_from_episodes(path, training, training)
            with self.assertRaisesRegex(ValueError, "Test scenarios must be distinct"):
                self.model_module.train_action_model_from_episodes(path, training, validation, test_scenarios=[training[0]])
            invalid = episode(80, "invalid")
            invalid["objectives"]["confidence"]["min"] = 90
            with self.assertRaisesRegex(ValueError, "does not satisfy"):
                self.model_module.train_action_model_from_episodes(path, [invalid], validation)
            same_scenario = self.model_module.copy.deepcopy(training[0])
            same_scenario["trajectory_objectives"] = {"energy": {"min": 20}}
            with self.assertRaisesRegex(ValueError, "scenarios must be distinct"):
                self.model_module.train_action_model_from_episodes(path, training, [same_scenario])
            invalid = episode(10, "override")
            with self.assertRaisesRegex(ValueError, "conflicts with a rule"):
                self.model_module.train_action_model_from_episodes(path, [invalid], validation)

    def test_task_outcomes_compare_paired_independent_results(self):
        records = [
            {"task_id": "a", "method": "policy", "success": True},
            {"task_id": "a", "method": "rule_baseline", "success": False},
            {"task_id": "b", "method": "policy", "success": False},
            {"task_id": "unpaired", "method": "rule_baseline", "success": True},
        ]
        result = self.model_module.evaluate_task_outcomes(records)
        self.assertEqual(result["methods"]["policy"], {"tasks": 2, "success_rate": 0.5})
        self.assertEqual(result["vs_rule_baseline"]["policy"], {"paired_tasks": 1, "success_rate_difference": 1.0})
        with self.assertRaisesRegex(ValueError, "unique"):
            self.model_module.evaluate_task_outcomes(records + [records[0]])
        with self.assertRaisesRegex(ValueError, "boolean"):
            self.model_module.evaluate_task_outcomes([{"task_id": "a", "method": "policy", "success": 1}])

    def test_task_outcomes_report_optional_paired_cost_and_latency(self):
        records = [
            {"task_id": "a", "method": "policy", "success": True, "latency_seconds": 2.0, "cost_usd": 0.03},
            {"task_id": "a", "method": "rule_baseline", "success": False, "latency_seconds": 1.0, "cost_usd": 0.01},
            {"task_id": "b", "method": "policy", "success": True, "latency_seconds": 4.0},
        ]
        result = self.model_module.evaluate_task_outcomes(records)
        self.assertEqual(result["methods"]["policy"]["mean_latency_seconds"], 3.0)
        self.assertEqual(result["methods"]["policy"]["latency_seconds_count"], 2)
        self.assertEqual(result["vs_rule_baseline"]["policy"]["mean_latency_seconds_difference"], 1.0)
        self.assertAlmostEqual(result["vs_rule_baseline"]["policy"]["mean_cost_usd_difference"], 0.02)
        with self.assertRaisesRegex(ValueError, "cost_usd"):
            self.model_module.evaluate_task_outcomes([{**records[0], "cost_usd": float("nan")}])

    def test_demonstrations_reject_trajectory_violations(self):
        episode = {"initial_state": {"energy": 22}, "inputs": [None, None],
                   "actions": ["learn", "rest"], "objectives": {"energy": {"min": 20}},
                   "trajectory_objectives": {"energy": {"min": 20}}}
        validation = self.model_module.copy.deepcopy(episode)
        validation["initial_state"]["energy"] = 23
        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(ValueError, "trajectory objectives"):
            self.model_module.train_action_model_from_episodes(
                os.path.join(directory, "model.dodl"), [episode], [validation], epochs=1)

    def test_json_cli_trains_and_evaluates_caller_data(self):
        script = self.model_module.__file__
        def episode(energy, text, group):
            return {"group": group, "initial_state": {"energy": energy},
                    "inputs": [{"value": text}], "actions": ["learn"],
                    "objectives": {"confidence": {"min": 55}},
                    "trajectory_objectives": {"energy": {"min": 20}}}

        with tempfile.TemporaryDirectory() as directory:
            dataset_path = os.path.join(directory, "dataset.json")
            model_path = os.path.join(directory, "model.dodl")
            training = episode(80, "training", "train")
            validation = episode(75, "validation", "validation")
            with open(dataset_path, "w", encoding="utf-8") as dataset:
                json.dump({"training": [training], "validation": [validation]}, dataset)
            result = subprocess.run([sys.executable, script, "--train-demonstrations", dataset_path,
                                     "--output", model_path, "--epochs", "1", "--seed", "7"],
                                    capture_output=True, text=True, check=True)
            self.assertIn("validation", json.loads(result.stdout))
            scenario = episode(70, "test", "test")
            del scenario["actions"]
            with open(dataset_path, "w", encoding="utf-8") as dataset:
                json.dump([scenario], dataset)
            result = subprocess.run([sys.executable, script, "--evaluate-scenarios", dataset_path,
                                     "--model", model_path], capture_output=True, text=True, check=True)
            self.assertIn("trajectory_success_rate", json.loads(result.stdout)["policy"])
            with open(dataset_path, "w", encoding="utf-8") as dataset:
                json.dump([{"task_id": "a", "method": "policy", "success": True}], dataset)
            result = subprocess.run([sys.executable, script, "--evaluate-outcomes", dataset_path],
                                    capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(result.stdout)["methods"]["policy"]["success_rate"], 1)
            with open(dataset_path, "w", encoding="utf-8") as dataset:
                json.dump([{"input": {"value": "unknown"}, "relevant_ids": []}], dataset)
            result = subprocess.run([sys.executable, script, "--evaluate-memory", dataset_path,
                                     "--model", model_path], capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(result.stdout)["false_positive_rate"], 0)

    def test_scenario_evaluation_compares_multi_step_outcomes_and_overrides(self):
        model = self.model_module.create_model()
        network = model["network"]
        network["outputSize"] = 4
        network["weights2"] = self.model_module.array("f", [0]) * (network["hiddenSize"] * 4)
        network["bias2"] = self.model_module.array("f", [0, 0, 2, 0])
        network["policyTrained"] = True
        original = self.model_module.serialize_model(model)
        scenarios = [
            {
                "initial_state": {"energy": 80, "curiosity": 50, "confidence": 50},
                "inputs": [{"type": "user_input", "value": "first"}, {"type": "user_input", "value": "second"}],
                "objectives": {"confidence": {"min": 60}},
            },
            {
                "initial_state": {"energy": 80, "curiosity": 60, "confidence": 45},
                "inputs": [None, None],
                "objectives": {"confidence": {"min": 50}},
            },
            {
                "initial_state": {"energy": 10, "curiosity": 50, "confidence": 50},
                "inputs": [None, None],
                "objectives": {"energy": {"min": 15}},
            },
        ]

        results = self.model_module.evaluate_action_scenarios(model, scenarios)
        policy = results["policy"]["scenarios"]
        baseline = results["rule_baseline"]["scenarios"]
        self.assertEqual(policy[0]["actions"], ["learn", "learn"])
        self.assertEqual(baseline[0]["actions"], ["observe", "observe"])
        self.assertTrue(policy[0]["success"])
        self.assertFalse(baseline[0]["success"])
        self.assertEqual(policy[1]["actions"][0], "learn")
        self.assertEqual(baseline[1]["actions"][0], "learn")
        self.assertEqual(policy[2]["actions"][0], "rest")
        self.assertEqual(baseline[2]["actions"][0], "rest")
        self.assertEqual(policy[2]["minimum_energy"], 10)
        self.assertEqual(policy[2]["decision_sources"][0], "safety_rule")
        self.assertGreater(results["policy"]["override_rate"], 0)
        self.assertGreater(results["policy"]["decision_source_counts"]["policy"], 0)
        self.assertEqual(self.model_module.serialize_model(model), original)

    def test_scenario_expected_actions_are_scored_independently(self):
        model = self.model_module.create_model()
        model["network"]["policyTrained"] = True
        scenario = {"initial_state": {"energy": 10}, "inputs": [None, None],
                    "objectives": {"energy": {"min": 10}}, "expected_actions": ["rest", None]}
        results = self.model_module.evaluate_action_scenarios(model, [scenario])
        self.assertEqual(results["policy"]["action_accuracy"], 1.0)
        self.assertEqual(results["policy"]["scenarios"][0]["labeled_actions"], 1)
        scenario["expected_actions"] = ["rest"]
        with self.assertRaisesRegex(ValueError, "expected_actions"):
            self.model_module.evaluate_action_scenarios(model, [scenario])

    def test_scenario_trajectory_objectives_check_initial_and_intermediate_state(self):
        model = self.model_module.create_model(seed=2)
        model["network"]["policyTrained"] = True
        scenario = {"initial_state": {"energy": 20}, "inputs": [None, None],
                    "objectives": {"energy": {"min": 20}},
                    "trajectory_objectives": {"energy": {"min": 20}}}
        results = self.model_module.evaluate_action_scenarios(model, [scenario])
        for result in results.values():
            self.assertTrue(result["scenarios"][0]["success"])
            self.assertFalse(result["scenarios"][0]["trajectory_success"])
            self.assertEqual(result["trajectory_success_rate"], 0)
        scenario["initial_state"]["energy"] = 19
        self.assertFalse(self.model_module.evaluate_action_scenarios(model, [scenario])["policy"]["scenarios"][0]["trajectory_success"])
        scenario["trajectory_objectives"] = {"energy": {"min": 30, "max": 20}}
        with self.assertRaisesRegex(ValueError, "min cannot exceed max"):
            self.model_module.evaluate_action_scenarios(model, [scenario])

    def test_demonstration_groups_cannot_overlap(self):
        episode = {"group": "source-a", "initial_state": {"energy": 80},
                   "inputs": [None], "actions": ["learn"],
                   "objectives": {"energy": {"min": 20}}}
        validation = self.model_module.copy.deepcopy(episode)
        validation["initial_state"]["energy"] = 75
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "model.dodl")
            with self.assertRaisesRegex(ValueError, "groups must be distinct"):
                self.model_module.train_action_model_from_episodes(path, [episode], [validation])
            validation["group"] = "source-b"
            test = {"group": "source-a", "inputs": [None], "objectives": {"energy": {"min": 0}}}
            with self.assertRaisesRegex(ValueError, "groups must be distinct"):
                self.model_module.train_action_model_from_episodes(path, [episode], [validation], test_scenarios=[test])

    def test_scenario_evaluation_rejects_invalid_scenarios(self):
        model = self.model_module.create_model()
        model["network"]["policyTrained"] = True
        for scenario in (
            {"inputs": [], "objectives": {"energy": {"min": 20}}},
            {"inputs": [None], "objectives": {"energy": {"min": 80, "max": 20}}},
            {"initial_state": {"energy": float("nan")}, "inputs": [None], "objectives": {"energy": {"min": 20}}},
            {"inputs": [None], "objectives": {"unknown": {"min": 20}}},
        ):
            with self.subTest(scenario=scenario), self.assertRaises(ValueError):
                self.model_module.evaluate_action_scenarios(model, [scenario])

    def test_train_pixel_model_writes_browser_compatible_network(self):
        with tempfile.TemporaryDirectory(prefix="pixel-model-tests-") as directory:
            path = os.path.join(directory, "pixel.dodl")
            metrics = []
            self.model_module.train_pixel_model(
                path,
                sample_count=8,
                epochs=1,
                seed=123,
                metrics_callback=lambda epoch, result: metrics.append((epoch, result)),
            )
            with open(path, "rb") as model_file:
                model_data = model_file.read()
            with open(os.path.splitext(path)[0] + ".F32.gguf", "rb") as gguf_file:
                gguf_data = gguf_file.read()

        restored = self.model_module.deserialize_model(model_data)

        network = restored["network"]
        self.assertEqual(
            (network["inputSize"], network["hiddenSize"], network["outputSize"]),
            (8, 32, 2),
        )
        self.assertEqual(len(metrics), 1)
        self.assertEqual(metrics[0][0], 1)
        self.assertTrue(all(math.isfinite(value) for value in metrics[0][1].values()))
        self.assertEqual(gguf_data, self.model_module.serialize_gguf_model(restored))

    def test_browser_pixel_inference_matches_python(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node.js is required for browser inference compatibility.")

        with tempfile.TemporaryDirectory(prefix="pixel-inference-tests-") as directory:
            path = os.path.join(directory, "pixel.dodl")
            model = self.model_module.train_pixel_model(
                path, sample_count=8, epochs=1, seed=123
            )
            inputs = self.model_module.array(
                "f", [0.2, 0.7, -0.3, 0.4, 0.1, -0.2, 1, 0.6]
            )
            network = self.model_module._network_from_model(model)
            expected = list(network.forward(inputs)["output"])
            module_path = os.path.join(
                os.path.dirname(self.model_module.__file__), "pixel_model.mjs"
            )
            script = """
import { readFile } from "node:fs/promises";
import { pathToFileURL } from "node:url";
const [modulePath, modelPath] = process.argv.slice(1);
const { parsePixelModel, runPixelModel } = await import(pathToFileURL(modulePath));
const bytes = await readFile(modelPath);
const buffer = bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength);
const model = parsePixelModel(buffer);
const output = runPixelModel(model, [0.2, 0.7, -0.3, 0.4, 0.1, -0.2, 1, 0.6]);
console.log(JSON.stringify(Array.from(output)));
"""
            result = subprocess.run(
                [node, "--input-type=module", "-e", script, module_path, path],
                check=True,
                capture_output=True,
                text=True,
            )

        actual = json.loads(result.stdout)
        for actual_value, expected_value in zip(actual, expected):
            self.assertAlmostEqual(actual_value, expected_value, places=5)

    def test_running_script_creates_default_model_file(self):
        script_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "model",
            "me.py",
        )
        with tempfile.TemporaryDirectory(prefix="model-cli-tests-") as directory:
            subprocess.run(
                [sys.executable, script_path],
                cwd=directory,
                check=True,
                capture_output=True,
                text=True,
            )
            model_path = os.path.join(directory, "noe-model.dodl")
            with open(model_path, "rb") as model_file:
                loaded_model = self.model_module.deserialize_model(model_file.read())
            gguf_path = os.path.join(directory, "noe-model.F32.gguf")
            with open(gguf_path, "rb") as model_file:
                gguf_data = model_file.read()

        self.assertEqual(loaded_model["version"], self.model_module.CONFIG["VERSION"])
        self.assertEqual(gguf_data[:4], b"GGUF")
        version, tensor_count, metadata_count = struct.unpack_from("<IQQ", gguf_data, 4)
        self.assertEqual(version, 3)
        self.assertEqual(tensor_count, 4)
        self.assertEqual(metadata_count, 12)
        self.assertIn(b"noesis.workspace_version", gguf_data)
        self.assertIn(b"noesis.workspace_format", gguf_data)
        self.assertIn(b"cycle_snapshot", gguf_data)
        self.assertIn(b"noesis.training_method", gguf_data)
        self.assertIn(b"noesis.feature_schema", gguf_data)
        self.assertIn(b"output-major-f32", gguf_data)
        metadata_offset = 24
        first_key_size = struct.unpack_from("<Q", gguf_data, metadata_offset)[0]
        metadata_offset += 8
        first_key = gguf_data[metadata_offset : metadata_offset + first_key_size]
        self.assertEqual(first_key, b"general.architecture")
        descriptor_offset = 24
        for _ in range(metadata_count):
            key_size = struct.unpack_from("<Q", gguf_data, descriptor_offset)[0]
            descriptor_offset += 8 + key_size
            value_type = struct.unpack_from("<I", gguf_data, descriptor_offset)[0]
            descriptor_offset += 4
            if value_type == 8:
                value_size = struct.unpack_from("<Q", gguf_data, descriptor_offset)[0]
                descriptor_offset += 8 + value_size
            else:
                descriptor_offset += 4
        tensor_name_size = struct.unpack_from("<Q", gguf_data, descriptor_offset)[0]
        descriptor_offset += 8
        tensor_name = gguf_data[descriptor_offset : descriptor_offset + tensor_name_size]
        self.assertEqual(tensor_name, b"network.weights1")
        for tensor_name in ("network.weights1", "network.bias1", "network.weights2", "network.bias2"):
            self.assertIn(tensor_name.encode("utf-8"), gguf_data)


if __name__ == "__main__":
    unittest.main()
