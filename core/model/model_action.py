# Copyright (c) Napol Thanarangkaun
# Licensed under the MIT License - See LICENSE file for details

import math
from array import array

from .model_config import CONFIG
from .model_network import softmax
from .model_state import ACTION_LABELS


def _action_policy_target(energy, curiosity, confidence):
    if energy < 20:
        return "rest"
    if curiosity > 70:
        return "explore"
    if confidence < 40:
        return "learn"
    return "observe"


def _action_policy_example(energy, curiosity, confidence, stability=80):
    inputs = array("f", [0]) * CONFIG["INPUT_SIZE"]
    inputs[0] = energy / 100
    inputs[1] = curiosity / 100
    inputs[2] = confidence / 100
    inputs[3] = stability / 100
    return inputs, _action_policy_target(energy, curiosity, confidence)


def _action_policy_validation_examples():
    return [
        _action_policy_example(energy, curiosity, confidence)
        for energy in (0, 19, 20, 50, 100)
        for curiosity in (0, 70, 71, 100)
        for confidence in (0, 39, 40, 60, 100)
    ]


def _action_policy_held_out_examples():
    return [
        _action_policy_example(energy, curiosity, confidence)
        for energy in (5, 15, 35, 65, 90)
        for curiosity in (10, 65, 75, 90)
        for confidence in (10, 35, 45, 75, 95)
    ]


def _action_policy_metrics(network, examples):
    correct = 0
    rule_baseline_correct = 0
    squared_error = 0.0
    cross_entropy = 0.0
    class_totals = {label: 0 for label in ACTION_LABELS}
    class_correct = {label: 0 for label in ACTION_LABELS}
    for inputs, target in examples:
        target_index = ACTION_LABELS.index(target)
        outputs = network.forward(inputs)["output"]
        prediction = ACTION_LABELS[max(range(len(ACTION_LABELS)), key=lambda index: outputs[index])]
        rule_prediction = _action_policy_target(
            inputs[0] * 100, inputs[1] * 100, inputs[2] * 100
        )
        if prediction == target:
            correct += 1
            class_correct[target] += 1
        if rule_prediction == target:
            rule_baseline_correct += 1
        class_totals[target] += 1
        for index, output in enumerate(outputs[: len(ACTION_LABELS)]):
            expected = 1.0 if index == target_index else 0.0
            squared_error += (output - expected) ** 2
        cross_entropy -= math.log(max(softmax(outputs[: len(ACTION_LABELS)])[target_index], 1e-12))
    sample_count = len(examples)
    return {
        "accuracy": correct / sample_count,
        "baseline_accuracy": max(class_totals.values()) / sample_count,
        "rule_baseline_accuracy": rule_baseline_correct / sample_count,
        "mse": squared_error / (sample_count * len(ACTION_LABELS)),
        "cross_entropy": cross_entropy / sample_count,
        "per_action_accuracy": {
            label: class_correct[label] / class_totals[label]
            if class_totals[label]
            else 0.0
            for label in ACTION_LABELS
        },
        "per_action_support": class_totals,
    }
