import unittest
from unittest.mock import patch

from model_test_support import ModelTestCase

NETWORK_KEYS = ("weights1", "bias1", "weights2", "bias2")


def _numpy_or_skip(test):
    try:
        import numpy  # noqa: F401
    except ImportError:
        test.skipTest("NumPy is optional.")


class BatchTrainingTests(ModelTestCase):
    def _twin_networks(self, seed=9, size=64):
        random = self.model_module.Random(seed)
        vectorized = self.model_module.TinyNetwork(random, input_size=size, hidden_size=size, output_size=4)
        reference = self.model_module.TinyNetwork(random, input_size=size, hidden_size=size, output_size=4)
        for key in NETWORK_KEYS:
            setattr(reference, key, self.model_module.array("f", getattr(vectorized, key)))
        examples = []
        for index in range(6):
            inputs = self.model_module.array("f", [random.float(-1, 1) for _ in range(size)])
            target = self.model_module.array("f", [1 if index % 4 == slot else 0 for slot in range(4)])
            examples.append((inputs, target))
        return vectorized, reference, examples

    def _assert_same_parameters(self, first, second):
        for key in NETWORK_KEYS:
            for left, right in zip(getattr(first, key), getattr(second, key)):
                self.assertAlmostEqual(left, right, places=4)

    def test_vectorized_batch_sgd_matches_pure_python(self):
        _numpy_or_skip(self)
        vectorized, reference, examples = self._twin_networks()
        options = {"loss": "cross_entropy", "weight_decay": 1e-3, "grad_clip": 1.0}
        self.assertIsNotNone(vectorized._numpy_views())
        for _ in range(4):
            vectorized.learn_batch(examples, 0.05, **options)
            with patch.dict(self.model_module.CONFIG, {"NUMPY_MIN_WEIGHTS": 10**9}):
                self.assertIsNone(reference._numpy_views())
                reference.learn_batch(examples, 0.05, **options)
        self._assert_same_parameters(vectorized, reference)

    def test_vectorized_batch_adam_matches_pure_python(self):
        _numpy_or_skip(self)
        from model.model_network import Adam

        vectorized, reference, examples = self._twin_networks(seed=4)
        fast_optimizer = Adam(vectorized)
        slow_optimizer = Adam(reference)
        for _ in range(4):
            vectorized.learn_batch(examples, 0.02, loss="mse", optimizer=fast_optimizer, weight_decay=1e-3)
            with patch.dict(self.model_module.CONFIG, {"NUMPY_MIN_WEIGHTS": 10**9}):
                reference.learn_batch(examples, 0.02, loss="mse", optimizer=slow_optimizer, weight_decay=1e-3)
        self._assert_same_parameters(vectorized, reference)

    def test_vectorized_batch_rejects_short_inputs(self):
        _numpy_or_skip(self)
        vectorized, _, examples = self._twin_networks()
        short = (self.model_module.array("f", [0.0]), examples[0][1])
        with self.assertRaisesRegex(ValueError, "shorter"):
            vectorized.learn_batch([short], 0.1)

    def test_from_arrays_wraps_parameters_without_drawing_random_numbers(self):
        source = self.model_module.TinyNetwork(self.model_module.Random(2))
        wrapped = self.model_module.TinyNetwork.from_arrays(
            source.input_size, source.hidden_size, source.output_size,
            source.weights1, source.bias1, source.weights2, source.bias2,
        )
        self.assertIs(wrapped.weights1, source.weights1)
        inputs = self.model_module.array("f", [0.5] * source.input_size)
        self.assertEqual(list(wrapped.forward(inputs)["output"]), list(source.forward(inputs)["output"]))


class EngineRuntimeTests(ModelTestCase):
    def test_loading_an_engine_does_not_advance_the_random_stream(self):
        model = self.model_module.create_model(seed=21)
        engine = self.model_module.AIEngine(model)
        self.assertEqual(engine.random.seed, model["randomSeed"])

    def test_action_effects_table_drives_state_changes_and_rewards(self):
        effects = self.model_module.ACTION_EFFECTS
        for action_type, effect in effects.items():
            engine = self.model_module.AIEngine()
            engine.state.update({"energy": 50, "curiosity": 50, "confidence": 50})
            before = dict(engine.state)
            engine.execute({"type": action_type})
            for key, change in effect["state"].items():
                self.assertEqual(engine.state[key], max(0, min(100, before[key] + change)))
        engine = self.model_module.AIEngine()
        engine.state["energy"] = 50
        engine.execute({"type": "observe"})
        self.assertEqual(engine.state["energy"], 49)
        perception = engine.observe(None)
        self.assertEqual(engine.evaluate(perception, {"type": "explore"}, {})["reward"], 1.5)

    def test_failing_event_callback_is_logged_and_ignored(self):
        def broken(event):
            raise RuntimeError("callback failed")

        engine = self.model_module.AIEngine(event_callback=broken)
        with self.assertLogs("model.model_engine", level="DEBUG") as logs:
            engine.step(None)
        self.assertTrue(any("event_callback raised" in line for line in logs.output))

    def test_observe_snapshot_excludes_the_superseded_workspace(self):
        engine = self.model_module.AIEngine()
        engine.step({"type": "user_input", "value": "hello"})
        snapshot = engine.observe(None)["state"]
        self.assertNotIn("workspace", snapshot)
        self.assertEqual(snapshot["cycle"], engine.state["cycle"])


class PropertyTests(ModelTestCase):
    SEEDS = range(1, 13)

    def test_serialization_round_trips_random_models(self):
        for seed in self.SEEDS:
            random = self.model_module.Random(seed)
            model = self.model_module.create_model(seed=seed)
            engine = self.model_module.AIEngine(model)
            for index in range(1 + seed % 5):
                engine.step({"type": "user_input", "value": f"word{random.next():.4f} topic{index}"})
            engine.sync_model()
            restored = self.model_module.deserialize_model(self.model_module.serialize_model(model))
            for key in NETWORK_KEYS:
                self.assertEqual(list(restored["network"][key]), list(model["network"][key]), (seed, key))
            self.assertEqual(restored["memory"], model["memory"], seed)
            self.assertEqual(restored["state"]["cycle"], model["state"]["cycle"], seed)

    def test_merge_of_same_shape_models_is_elementwise_interpolation(self):
        for seed in self.SEEDS:
            model_a = self.model_module.create_model(seed=seed)
            model_b = self.model_module.create_model(seed=seed + 100)
            for alpha in (0, 0.25, 0.5, 1):
                merged = self.model_module.merge_models(model_a, model_b, alpha=alpha)
                for key in NETWORK_KEYS:
                    for first, second, blended in zip(model_a["network"][key], model_b["network"][key], merged["network"][key]):
                        self.assertAlmostEqual((1 - alpha) * first + alpha * second, blended, places=5)
            self.assertEqual(
                list(self.model_module.merge_models(model_a, model_b, alpha=1)["network"]["weights1"]),
                list(model_b["network"]["weights1"]),
            )

    def test_recall_returns_the_best_matches_in_order(self):
        for seed in self.SEEDS:
            random = self.model_module.Random(seed)
            vocabulary = ["alpha", "beta", "gamma", "delta", "omega", "sigma"]
            memory = self.model_module.MemoryStore()
            for _ in range(20):
                words = [vocabulary[int(random.next() * len(vocabulary))] for _ in range(3)]
                memory.add({"input": {"value": " ".join(words)}, "action": "observe", "reward": 1})
            matches = memory.recall({"value": "alpha beta"}, count=4)
            self.assertLessEqual(len(matches), 4)
            keys = [(match["relevance"], match["recency"]) for match in matches]
            self.assertEqual(keys, sorted(keys, reverse=True), seed)


if __name__ == "__main__":
    unittest.main()
