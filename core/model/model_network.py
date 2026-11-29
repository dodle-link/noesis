# Copyright (c) Napol Thanarangkaun
# Licensed under the MIT License - See LICENSE file for details

import math
from array import array

from .model_config import CONFIG
from .model_utils import Random, clamp

_numpy_module = None


def _numpy():
    """Return NumPy when installed, else None; imported lazily so small networks never pay for it."""
    global _numpy_module
    if _numpy_module is None:
        try:
            import numpy  # pyright: ignore[reportMissingImports]
        except ImportError:
            numpy = False
        _numpy_module = numpy
    return _numpy_module or None


def softmax(values):
    peak = max(values)
    exponentials = [math.exp(value - peak) for value in values]
    total = sum(exponentials)
    return [value / total for value in exponentials]


class Adam:
    """Adam with decoupled weight decay for the four TinyNetwork parameter arrays."""

    def __init__(self, network, beta1=0.9, beta2=0.999, epsilon=1e-8):
        self.beta1 = beta1
        self.beta2 = beta2
        self.epsilon = epsilon
        self.steps = 0
        sizes = (len(network.weights1), len(network.bias1), len(network.weights2), len(network.bias2))
        self.first_moments = [[0.0] * size for size in sizes]
        self.second_moments = [[0.0] * size for size in sizes]

    def update(self, parameters, gradients, learning_rate, weight_decay=0.0):
        self.steps += 1
        first_correction = 1 - self.beta1**self.steps
        second_correction = 1 - self.beta2**self.steps
        np = _numpy()
        for position, (values, gradient) in enumerate(zip(parameters, gradients)):
            is_weight = position in (0, 2)
            if np is not None and isinstance(gradient, np.ndarray):
                self._update_vectorized(
                    np, position, values, gradient, learning_rate, weight_decay, first_correction, second_correction
                )
                continue
            first = self.first_moments[position]
            second = self.second_moments[position]
            for index, step in enumerate(gradient):
                first[index] = self.beta1 * first[index] + (1 - self.beta1) * step
                second[index] = self.beta2 * second[index] + (1 - self.beta2) * step * step
                value = values[index]
                if weight_decay and is_weight:
                    value -= learning_rate * weight_decay * value
                value += (
                    learning_rate * (first[index] / first_correction)
                    / (math.sqrt(second[index] / second_correction) + self.epsilon)
                )
                values[index] = clamp(value, CONFIG["MIN_WEIGHT"], CONFIG["MAX_WEIGHT"]) if is_weight else value

    def _update_vectorized(
        self, np, position, values, gradient, learning_rate, weight_decay, first_correction, second_correction
    ):
        # Moments stay NumPy arrays once a network has taken a vectorized step.
        for moments in (self.first_moments, self.second_moments):
            if not isinstance(moments[position], np.ndarray):
                moments[position] = np.asarray(moments[position], dtype=np.float64)
        first = self.first_moments[position]
        second = self.second_moments[position]
        first *= self.beta1
        first += (1 - self.beta1) * gradient
        second *= self.beta2
        second += (1 - self.beta2) * gradient * gradient
        is_weight = position in (0, 2)
        if weight_decay and is_weight:
            values -= learning_rate * weight_decay * values
        values += (
            learning_rate * (first / first_correction) / (np.sqrt(second / second_correction) + self.epsilon)
        ).astype(values.dtype)
        if is_weight:
            np.clip(values, CONFIG["MIN_WEIGHT"], CONFIG["MAX_WEIGHT"], out=values)


class TinyNetwork:
    @classmethod
    def from_arrays(cls, input_size, hidden_size, output_size, weights1, bias1, weights2, bias2):
        """Wrap existing parameter arrays without drawing any random numbers."""
        network = cls.__new__(cls)
        network.input_size = input_size
        network.hidden_size = hidden_size
        network.output_size = output_size
        network.weights1 = weights1
        network.bias1 = bias1
        network.weights2 = weights2
        network.bias2 = bias2
        return network

    def __init__(self, random=None, *, input_size=None, hidden_size=None, output_size=None):
        self.input_size = input_size or CONFIG["INPUT_SIZE"]
        self.hidden_size = hidden_size or CONFIG["HIDDEN_SIZE"]
        self.output_size = output_size or CONFIG["OUTPUT_SIZE"]
        self.weights1 = array("f", [0]) * (self.input_size * self.hidden_size)
        self.bias1 = array("f", [0]) * self.hidden_size
        self.weights2 = array("f", [0]) * (self.hidden_size * self.output_size)
        self.bias2 = array("f", [0]) * self.output_size
        self.initialize(random or Random())

    def initialize(self, random):
        # He-uniform for the ReLU layer, Glorot-uniform for the linear output layer.
        limit1 = math.sqrt(6 / self.input_size)
        limit2 = math.sqrt(6 / (self.hidden_size + self.output_size))
        for index in range(len(self.weights1)):
            self.weights1[index] = random.float(-limit1, limit1)
        for index in range(len(self.weights2)):
            self.weights2[index] = random.float(-limit2, limit2)
        self.bias1 = array("f", [0]) * self.hidden_size
        self.bias2 = array("f", [0]) * self.output_size

    @staticmethod
    def relu(value):
        return max(0, value)

    def _numpy_views(self):
        """Zero-copy float32 views of the weights, or None when the pure-Python path applies."""
        if self.input_size * self.hidden_size < CONFIG["NUMPY_MIN_WEIGHTS"]:
            return None
        arrays = (self.weights1, self.bias1, self.weights2, self.bias2)
        if any(not isinstance(values, array) or values.typecode != "f" for values in arrays):
            return None
        np = _numpy()
        if np is None:
            return None
        weights1, bias1, weights2, bias2 = (np.frombuffer(values, dtype=np.float32) for values in arrays)
        return (
            np,
            weights1.reshape(self.hidden_size, self.input_size),
            bias1,
            weights2.reshape(self.output_size, self.hidden_size),
            bias2,
        )

    def forward(self, input_vector):
        if len(input_vector) < self.input_size:
            raise ValueError("Input vector is shorter than the network input size.")
        views = self._numpy_views()
        if views is not None:
            np, weights1, bias1, weights2, bias2 = views
            inputs = np.asarray(input_vector[: self.input_size], dtype=np.float32)
            hidden = np.maximum(weights1 @ inputs + bias1, 0)
            output = weights2 @ hidden + bias2
            return {
                "hidden": array("f", hidden.astype(np.float32).tobytes()),
                "output": array("f", output.astype(np.float32).tobytes()),
            }
        input_size = self.input_size
        hidden_size = self.hidden_size
        inputs = input_vector[:input_size]
        hidden = array("f", [0]) * hidden_size
        output = array("f", [0]) * self.output_size
        for hidden_index in range(hidden_size):
            total = self.bias1[hidden_index]
            start = hidden_index * input_size
            for value, weight in zip(inputs, self.weights1[start : start + input_size]):
                total += value * weight
            hidden[hidden_index] = self.relu(total)
        for output_index in range(self.output_size):
            total = self.bias2[output_index]
            start = output_index * hidden_size
            for value, weight in zip(hidden, self.weights2[start : start + hidden_size]):
                total += value * weight
            output[output_index] = total
        return {"hidden": hidden, "output": output}

    def probabilities(self, input_vector):
        return softmax(self.forward(input_vector)["output"])

    def _gradients(self, input_vector, target, loss, grad_clip):
        """Ascent-direction gradients for weights1, bias1, weights2, bias2 of one example (pure Python)."""
        result = self.forward(input_vector)
        hidden = result["hidden"]
        output = result["output"]
        predicted = softmax(output) if loss == "cross_entropy" else output
        output_errors = [target[index] - predicted[index] for index in range(self.output_size)]
        if grad_clip is not None:
            output_errors = [clamp(error, -grad_clip, grad_clip) for error in output_errors]
        hidden_errors = [0.0] * self.hidden_size
        for hidden_index in range(self.hidden_size):
            if hidden[hidden_index] <= 0:
                continue
            total = sum(
                output_errors[output_index] * self.weights2[output_index * self.hidden_size + hidden_index]
                for output_index in range(self.output_size)
            )
            hidden_errors[hidden_index] = clamp(total, -grad_clip, grad_clip) if grad_clip is not None else total
        grad_weights2 = [error * value for error in output_errors for value in hidden]
        grad_weights1 = [error * value for error in hidden_errors for value in input_vector[: self.input_size]]
        return grad_weights1, hidden_errors, grad_weights2, output_errors

    def _mean_gradients(self, examples, loss, grad_clip):
        """Mean gradients over a batch as flat lists, accumulated one example at a time."""
        totals = None
        for input_vector, target in examples:
            gradients = self._gradients(input_vector, target, loss, grad_clip)
            if totals is None:
                totals = [list(values) for values in gradients]
            else:
                for total, values in zip(totals, gradients):
                    for index, value in enumerate(values):
                        total[index] += value
        if totals is None:
            raise ValueError("examples must not be empty.")
        scale = 1 / len(examples)
        return [[value * scale for value in values] for values in totals]

    def _mean_gradients_numpy(self, views, examples, loss, grad_clip):
        """Mean gradients over a batch as flat float32 arrays, using matrix products."""
        np, weights1, bias1, weights2, bias2 = views
        if any(len(input_vector) < self.input_size for input_vector, _ in examples):
            raise ValueError("Input vector is shorter than the network input size.")
        inputs = np.asarray([input_vector[: self.input_size] for input_vector, _ in examples], dtype=np.float32)
        targets = np.asarray([target for _, target in examples], dtype=np.float32)
        hidden = np.maximum(inputs @ weights1.T + bias1, 0)
        predicted = hidden @ weights2.T + bias2
        if loss == "cross_entropy":
            exponentials = np.exp(predicted - predicted.max(axis=1, keepdims=True))
            predicted = exponentials / exponentials.sum(axis=1, keepdims=True)
        output_errors = targets - predicted
        if grad_clip is not None:
            output_errors = np.clip(output_errors, -grad_clip, grad_clip)
        hidden_errors = (output_errors @ weights2) * (hidden > 0)
        if grad_clip is not None:
            hidden_errors = np.clip(hidden_errors, -grad_clip, grad_clip)
        scale = np.float32(1 / len(examples))
        return (
            ((hidden_errors.T @ inputs) * scale).ravel(),
            hidden_errors.sum(axis=0) * scale,
            ((output_errors.T @ hidden) * scale).ravel(),
            output_errors.sum(axis=0) * scale,
        )

    def learn_batch(
        self, examples, learning_rate, *, loss="mse", weight_decay=0.0, grad_clip=None, optimizer=None
    ):
        """One update from the mean gradient of (input, target) pairs, using plain SGD or an Adam optimizer."""
        if loss not in ("mse", "cross_entropy"):
            raise ValueError("loss must be 'mse' or 'cross_entropy'.")
        if not examples:
            raise ValueError("examples must not be empty.")
        views = self._numpy_views()
        if views is not None:
            gradients = self._mean_gradients_numpy(views, examples, loss, grad_clip)
            parameters = (views[1].reshape(-1), views[2], views[3].reshape(-1), views[4])
        else:
            gradients = self._mean_gradients(examples, loss, grad_clip)
            parameters = (self.weights1, self.bias1, self.weights2, self.bias2)
        if optimizer is not None:
            optimizer.update(parameters, gradients, learning_rate, weight_decay)
            return
        decay = learning_rate * weight_decay
        if views is not None:
            np = views[0]
            for position, (values, gradient) in enumerate(zip(parameters, gradients)):
                if position in (0, 2):
                    if decay:
                        values *= 1 - decay
                    values += learning_rate * gradient
                    np.clip(values, CONFIG["MIN_WEIGHT"], CONFIG["MAX_WEIGHT"], out=values)
                else:
                    values += learning_rate * gradient
            return
        for position, (values, gradient) in enumerate(zip(parameters, gradients)):
            is_weight = position in (0, 2)
            for index, step in enumerate(gradient):
                value = values[index]
                if decay and is_weight:
                    value -= decay * value
                value += learning_rate * step
                values[index] = clamp(value, CONFIG["MIN_WEIGHT"], CONFIG["MAX_WEIGHT"]) if is_weight else value

    def learn(self, input_vector, target, learning_rate, *, loss="mse", weight_decay=0.0, grad_clip=None):
        """One SGD step; loss is "mse" on raw outputs or "cross_entropy" on softmax(outputs)."""
        self.learn_batch(
            [(input_vector, target)], learning_rate, loss=loss, weight_decay=weight_decay, grad_clip=grad_clip
        )

