# Copyright (c) Napol Thanarangkaun
# Licensed under the MIT License - See LICENSE file for details

import copy
import math
import secrets
from array import array

from .model_formats import validate_model
from .model_io import load_model_file
from .model_utils import now

SHAPE_KEYS = ("inputSize", "hiddenSize", "outputSize")


def _expected_lengths(shape):
    input_size, hidden_size, output_size = shape
    if any(not isinstance(size, int) or size <= 0 for size in shape):
        raise ValueError("Models have invalid network shapes.")
    return {
        "weights1": input_size * hidden_size,
        "bias1": hidden_size,
        "weights2": hidden_size * output_size,
        "bias2": output_size,
    }


def _adapt_to_shape(network_a, shape_a, network_b, shape_b):
    """Copy model A's overlapping top-left block into model B's layout; the rest keeps B's values."""
    input_size, hidden_size, output_size = shape_b
    adapted = {}
    for key, rows_a, columns_a, rows_b, columns_b in (
        ("weights1", shape_a[1], shape_a[0], hidden_size, input_size),
        ("weights2", shape_a[2], shape_a[1], output_size, hidden_size),
    ):
        values = list(network_b[key])
        source = network_a[key]
        for row in range(min(rows_a, rows_b)):
            for column in range(min(columns_a, columns_b)):
                values[row * columns_b + column] = source[row * columns_a + column]
        adapted[key] = values

    for key, source_size, target_size in (
        ("bias1", shape_a[1], hidden_size),
        ("bias2", shape_a[2], output_size),
    ):
        values = list(network_b[key])
        values[: min(source_size, target_size)] = network_a[key][: min(source_size, target_size)]
        adapted[key] = values
    return adapted


def merge_models(model_a, model_b, alpha=0.5):
    """Linearly blend two networks; model B's shape wins and model A only fills the overlapping block.

    Independently trained networks are not weight-aligned, so blending them usually lowers quality.
    """
    if not isinstance(model_a, dict):
        model_a = load_model_file(model_a)
    if not isinstance(model_b, dict):
        model_b = load_model_file(model_b)
    validate_model(model_a)
    validate_model(model_b)
    if isinstance(alpha, bool) or not isinstance(alpha, (int, float)) or not math.isfinite(alpha):
        raise ValueError("alpha must be a finite number between 0 and 1.")
    if not 0 <= alpha <= 1:
        raise ValueError("alpha must be between 0 and 1.")
    if model_a["version"] != model_b["version"]:
        raise ValueError("Models must have matching versions.")

    network_a = model_a["network"]
    network_b = model_b["network"]
    if (network_a.get("policyTrained") and network_b.get("policyTrained")
            and network_a.get("featureSchema", "unspecified") != network_b.get("featureSchema", "unspecified")):
        raise ValueError("Trained policies must have matching feature schemas to merge.")
    shape_a = tuple(network_a[key] for key in SHAPE_KEYS)
    shape_b = tuple(network_b[key] for key in SHAPE_KEYS)
    lengths_a = _expected_lengths(shape_a)
    lengths_b = _expected_lengths(shape_b)
    for key in lengths_a:
        if len(network_a[key]) != lengths_a[key] or len(network_b[key]) != lengths_b[key]:
            raise ValueError(f"Models have invalid {key} array lengths.")

    merged = copy.deepcopy(model_a)
    merged["id"] = list(secrets.token_bytes(16))
    merged["createdAt"] = now()
    merged["updatedAt"] = merged["createdAt"]
    for key, size in zip(SHAPE_KEYS, shape_b):
        merged["network"][key] = size

    adapted_a = _adapt_to_shape(network_a, shape_a, network_b, shape_b)
    for key in lengths_b:
        merged["network"][key] = array(
            "f",
            ((1 - alpha) * value_a + alpha * value_b for value_a, value_b in zip(adapted_a[key], network_b[key])),
        )
    merged["network"]["policyTrained"] = bool(
        network_a.get("policyTrained", False)
        and network_b.get("policyTrained", False)
    )
    merged["network"]["trainingMethod"] = "weight-merge-v1"
    merged["network"]["featureSchema"] = (
        network_a.get("featureSchema", "unspecified")
        if network_a.get("featureSchema") == network_b.get("featureSchema")
        else "unspecified"
    )

    return merged
