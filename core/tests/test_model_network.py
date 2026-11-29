import math
import unittest
from unittest.mock import patch

from model_test_support import ModelTestCase


class NetworkTests(ModelTestCase):
    def test_tiny_network_backprop_uses_pre_update_output_weights(self):
        network = self.model_module.TinyNetwork(self.model_module.Random(1))
        network.input_size = 1
        network.hidden_size = 1
        network.output_size = 1
        network.weights1 = self.model_module.array("f", [1])
        network.bias1 = self.model_module.array("f", [0])
        network.weights2 = self.model_module.array("f", [2])
        network.bias2 = self.model_module.array("f", [0])

        network.learn(
            self.model_module.array("f", [1]),
            self.model_module.array("f", [0]),
            0.1,
        )

        self.assertAlmostEqual(network.weights2[0], 1.8)
        self.assertAlmostEqual(network.weights1[0], 0.6)

    def test_network_weight_decay_and_gradient_clipping(self):
        one = self.model_module.array("f", [1])
        zero = self.model_module.array("f", [0])
        decayed = self._single_unit_network()
        decayed.learn(one, zero, 0.1, weight_decay=1.0)
        self.assertAlmostEqual(decayed.weights2[0], 1.6)
        self.assertAlmostEqual(decayed.weights1[0], 0.5)
        clipped = self._single_unit_network()
        clipped.learn(one, zero, 0.1, grad_clip=0.5)
        self.assertAlmostEqual(clipped.weights2[0], 1.95)
        self.assertAlmostEqual(clipped.weights1[0], 0.95)
        with self.assertRaisesRegex(ValueError, "loss"):
            clipped.learn(one, zero, 0.1, loss="hinge")

    def test_cross_entropy_learning_moves_probability_toward_target(self):
        network = self.model_module.TinyNetwork(
            self.model_module.Random(3), input_size=2, hidden_size=4, output_size=3
        )
        inputs = self.model_module.array("f", [1, 0.5])
        target = self.model_module.array("f", [0, 1, 0])
        before = network.probabilities(inputs)[1]
        for _ in range(50):
            network.learn(inputs, target, 0.1, loss="cross_entropy")
        after = network.probabilities(inputs)
        self.assertGreater(after[1], max(before, 0.9))
        self.assertAlmostEqual(sum(after), 1.0)

    def test_learn_batch_of_one_matches_learn_and_averages_larger_batches(self):
        one = self.model_module.array("f", [1])
        zero = self.model_module.array("f", [0])
        single = self._single_unit_network()
        batched = self._single_unit_network()
        single.learn(one, zero, 0.1, weight_decay=1.0, grad_clip=0.5)
        batched.learn_batch([(one, zero)], 0.1, weight_decay=1.0, grad_clip=0.5)
        for key in ("weights1", "bias1", "weights2", "bias2"):
            self.assertAlmostEqual(getattr(single, key)[0], getattr(batched, key)[0], places=6)
        averaged = self._single_unit_network()
        averaged.learn_batch([(one, zero), (one, zero)], 0.1)
        reference = self._single_unit_network()
        reference.learn(one, zero, 0.1)
        self.assertAlmostEqual(averaged.weights2[0], reference.weights2[0], places=6)
        with self.assertRaisesRegex(ValueError, "empty"):
            averaged.learn_batch([], 0.1)

    def test_adam_batches_move_probability_toward_target(self):
        from model.model_network import Adam

        network = self.model_module.TinyNetwork(
            self.model_module.Random(3), input_size=2, hidden_size=4, output_size=3
        )
        optimizer = Adam(network)
        inputs = self.model_module.array("f", [1, 0.5])
        target = self.model_module.array("f", [0, 1, 0])
        before = network.probabilities(inputs)[1]
        for _ in range(50):
            network.learn_batch([(inputs, target)] * 4, 0.02, loss="cross_entropy", optimizer=optimizer)
        self.assertGreater(network.probabilities(inputs)[1], max(before, 0.9))

    def test_initial_weights_scale_with_layer_fan_in(self):
        network = self.model_module.TinyNetwork(self.model_module.Random(5))
        limit = math.sqrt(6 / network.input_size)
        self.assertLessEqual(max(abs(value) for value in network.weights1), limit)
        self.assertGreater(max(abs(value) for value in network.weights1), 0.1)

    def test_numpy_path_matches_pure_python(self):
        try:
            import numpy  # noqa: F401
        except ImportError:
            self.skipTest("NumPy is optional.")
        random = self.model_module.Random(9)
        vectorized = self.model_module.TinyNetwork(random, input_size=64, hidden_size=64, output_size=4)
        reference = self.model_module.TinyNetwork(random, input_size=64, hidden_size=64, output_size=4)
        for key in ("weights1", "bias1", "weights2", "bias2"):
            setattr(reference, key, self.model_module.array("f", getattr(vectorized, key)))
        inputs = self.model_module.array("f", [random.float(-1, 1) for _ in range(64)])
        target = self.model_module.array("f", [0, 0, 1, 0])
        with patch.dict(self.model_module.CONFIG, {"NUMPY_MIN_WEIGHTS": 10**9}):
            self.assertIsNone(reference._numpy_views())
        self.assertIsNotNone(vectorized._numpy_views())
        for _ in range(5):
            vectorized.learn(inputs, target, 0.05, loss="cross_entropy", weight_decay=1e-3, grad_clip=1.0)
            with patch.dict(self.model_module.CONFIG, {"NUMPY_MIN_WEIGHTS": 10**9}):
                reference.learn(inputs, target, 0.05, loss="cross_entropy", weight_decay=1e-3, grad_clip=1.0)
        for key in ("weights1", "bias1", "weights2", "bias2"):
            for first, second in zip(getattr(vectorized, key), getattr(reference, key)):
                self.assertAlmostEqual(first, second, places=4)
        with patch.dict(self.model_module.CONFIG, {"NUMPY_MIN_WEIGHTS": 10**9}):
            expected = reference.forward(inputs)["output"]
        for first, second in zip(vectorized.forward(inputs)["output"], expected):
            self.assertAlmostEqual(first, second, places=4)


if __name__ == "__main__":
    unittest.main()
