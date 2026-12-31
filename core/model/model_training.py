# Copyright (c) Napol Thanarangkaun
# Licensed under the MIT License - See LICENSE file for details

import copy
import json
import math
import os
from array import array
from typing import Any, cast

from .model_action import _action_policy_example, _action_policy_metrics, _action_policy_validation_examples
from .model_engine import AIEngine
from .model_evaluation import _network_from_model, evaluate_action_scenarios
from .model_formats import serialize_gguf_model, serialize_model, validate_model
from .model_io import _write_model_artifacts, create_model, load_model_file
from .model_network import Adam, TinyNetwork
from .model_pixel import _pixel_training_example, _pixel_validation_metrics
from .model_state import (
    ACTION_LABELS,
    FEATURE_TEXT_LENGTH,
    PIXEL_INPUT_SIZE,
    PIXEL_OUTPUT_SIZE,
)
from .model_utils import Random, now, random_int

ACTION_LEARNING_RATE = 0.05
ACTION_LEARNING_RATE_DECAY = 0.1
ACTION_WEIGHT_DECAY = 1e-4
ACTION_GRAD_CLIP = 1.0
ACTION_ADAM_LEARNING_RATE = 0.005
PIXEL_LEARNING_RATE = 0.01


def train_action_model(
    path="noe-action-model.dodl",
    sample_count=1200,
    epochs=20,
    seed=None,
    patience=5,
    metrics_callback=None,
    batch_size=1,
    optimizer="sgd",
):
    if not isinstance(sample_count, int) or isinstance(sample_count, bool) or sample_count < 1:
        raise ValueError("sample_count must be a positive integer.")
    if not isinstance(epochs, int) or isinstance(epochs, bool) or epochs < 1:
        raise ValueError("epochs must be a positive integer.")
    if not isinstance(patience, int) or isinstance(patience, bool) or patience < 1:
        raise ValueError("patience must be a positive integer.")
    if not isinstance(batch_size, int) or isinstance(batch_size, bool) or batch_size < 1:
        raise ValueError("batch_size must be a positive integer.")
    if optimizer not in ("sgd", "adam"):
        raise ValueError("optimizer must be 'sgd' or 'adam'.")
    if metrics_callback is not None and not callable(metrics_callback):
        raise ValueError("metrics_callback must be callable.")

    random = Random(seed if seed is not None else random_int(1, 0xFFFFFFFF))
    model = create_model(seed=random.seed)
    network = TinyNetwork(random, output_size=len(ACTION_LABELS))
    adam = Adam(network) if optimizer == "adam" else None
    base_learning_rate = ACTION_ADAM_LEARNING_RATE if adam else ACTION_LEARNING_RATE
    for hidden_index in range(network.hidden_size):
        start = hidden_index * network.input_size
        for input_index in range(FEATURE_TEXT_LENGTH, network.input_size):
            network.weights1[start + input_index] = 0

    examples = [
        _action_policy_example(
            random.float(0, 100),
            random.float(0, 100),
            random.float(0, 100),
        )
        for _ in range(sample_count)
    ]
    validation_examples = _action_policy_validation_examples()
    best_score = (-1.0, float("inf"))
    best_weights = None
    stale_epochs = 0
    for epoch in range(1, epochs + 1):
        for index in range(sample_count - 1, 0, -1):
            swap_index = int(random.next() * (index + 1))
            examples[index], examples[swap_index] = examples[swap_index], examples[index]
        learning_rate = base_learning_rate / (1 + ACTION_LEARNING_RATE_DECAY * (epoch - 1))
        for start in range(0, sample_count, batch_size):
            batch = []
            for inputs, label in examples[start : start + batch_size]:
                targets = array("f", [0]) * len(ACTION_LABELS)
                targets[ACTION_LABELS.index(label)] = 1
                batch.append((inputs, targets))
            if batch_size == 1 and adam is None:
                network.learn(
                    batch[0][0], batch[0][1], learning_rate,
                    loss="cross_entropy", weight_decay=ACTION_WEIGHT_DECAY, grad_clip=ACTION_GRAD_CLIP,
                )
            else:
                network.learn_batch(
                    batch, learning_rate, loss="cross_entropy", weight_decay=ACTION_WEIGHT_DECAY,
                    grad_clip=ACTION_GRAD_CLIP, optimizer=adam,
                )
        metrics = _action_policy_metrics(network, validation_examples)
        if metrics_callback is not None:
            metrics_callback(epoch, metrics)
        score = (metrics["accuracy"], -metrics["cross_entropy"])
        if score > best_score:
            best_score = score
            best_weights = {
                key: array("f", getattr(network, key))
                for key in ("weights1", "bias1", "weights2", "bias2")
            }
            stale_epochs = 0
        else:
            stale_epochs += 1
            if stale_epochs >= patience:
                break

    for key, values in (best_weights or {}).items():
        setattr(network, key, values)

    model["randomSeed"] = random.seed
    model["network"] = {
        "inputSize": network.input_size,
        "hiddenSize": network.hidden_size,
        "outputSize": network.output_size,
        "weights1": network.weights1,
        "bias1": network.bias1,
        "weights2": network.weights2,
        "bias2": network.bias2,
        "policyTrained": True,
        "trainingMethod": "threshold-imitation-v2",
        "featureSchema": "action-state-text-v1",
    }
    model["updatedAt"] = now()
    gguf_path = os.path.splitext(os.fsdecode(path))[0] + ".F32.gguf"
    _write_model_artifacts(
        ((path, serialize_model(model)), (gguf_path, serialize_gguf_model(model)))
    )
    return model


def train_pixel_model(
    path="noe-pixel-model.dodl",
    sample_count=1200,
    epochs=12,
    seed=None,
    patience=4,
    metrics_callback=None,
):
    if not isinstance(sample_count, int) or sample_count < 1:
        raise ValueError("sample_count must be a positive integer.")
    if not isinstance(epochs, int) or epochs < 1:
        raise ValueError("epochs must be a positive integer.")
    if not isinstance(patience, int) or patience < 1:
        raise ValueError("patience must be a positive integer.")
    if metrics_callback is not None and not callable(metrics_callback):
        raise ValueError("metrics_callback must be callable.")

    random = Random(seed if seed is not None else random_int(1, 0xFFFFFFFF))
    model = create_model(seed=random.seed)
    network = TinyNetwork(random, input_size=PIXEL_INPUT_SIZE, output_size=PIXEL_OUTPUT_SIZE)

    validation_count = max(128, min(512, sample_count // 5))
    validation_examples = [_pixel_training_example(random) for _ in range(validation_count)]
    examples = [_pixel_training_example(random) for _ in range(sample_count)]
    best_loss = float("inf")
    best_weights = None
    stale_epochs = 0
    for epoch in range(1, epochs + 1):
        for index in range(sample_count - 1, 0, -1):
            swap_index = int(random.next() * (index + 1))
            examples[index], examples[swap_index] = examples[swap_index], examples[index]
        learning_rate = PIXEL_LEARNING_RATE / (1 + ACTION_LEARNING_RATE_DECAY * (epoch - 1))
        for inputs, targets in examples:
            network.learn(inputs, targets, learning_rate, weight_decay=ACTION_WEIGHT_DECAY)
        metrics = _pixel_validation_metrics(network, validation_examples)
        if metrics_callback is not None:
            metrics_callback(epoch, metrics)
        if metrics["mse"] < best_loss:
            best_loss = metrics["mse"]
            best_weights = {
                key: array("f", getattr(network, key))
                for key in ("weights1", "bias1", "weights2", "bias2")
            }
            stale_epochs = 0
        else:
            stale_epochs += 1
            if stale_epochs >= patience:
                break

    for key, values in (best_weights or {}).items():
        setattr(network, key, values)

    model["randomSeed"] = random.seed
    model["network"] = {
        "inputSize": network.input_size,
        "hiddenSize": network.hidden_size,
        "outputSize": network.output_size,
        "weights1": network.weights1,
        "bias1": network.bias1,
        "weights2": network.weights2,
        "bias2": network.bias2,
        "trainingMethod": "pixel-steering-v1",
        "featureSchema": "pixel-steering-v1",
    }
    model["updatedAt"] = now()
    gguf_path = os.path.splitext(os.fsdecode(path))[0] + ".F32.gguf"
    _write_model_artifacts(
        ((path, serialize_model(model)), (gguf_path, serialize_gguf_model(model)))
    )
    return model


def train_action_model_from_outcomes(
    model, episodes=None, *, path=None, epochs=3, learning_rate=0.02, seed=1
):
    """Fine-tune a trained policy with reward-weighted policy-gradient steps on recorded outcomes.

    Episodes default to the model's own memory. Actions that earned more than the mean reward
    are reinforced and those that earned less are discouraged; rules still override the policy.
    """
    if not isinstance(model, dict):
        model = load_model_file(model)
    validate_model(model)
    network_info = model["network"]
    if not network_info.get("policyTrained") or network_info["outputSize"] < len(ACTION_LABELS):
        raise ValueError("A trained action policy is required.")
    if not isinstance(epochs, int) or isinstance(epochs, bool) or epochs < 1:
        raise ValueError("epochs must be a positive integer.")
    if isinstance(learning_rate, bool) or not isinstance(learning_rate, (int, float)) or not 0 < learning_rate < math.inf:
        raise ValueError("learning_rate must be a positive finite number.")
    if not isinstance(seed, int) or isinstance(seed, bool):
        raise ValueError("seed must be an integer.")

    def finite_number(value):
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

    metrics = ("energy", "curiosity", "confidence")
    candidates: list[Any] = model["memory"] if episodes is None else episodes
    usable: list[Any] = [
        episode for episode in candidates
        if isinstance(episode, dict) and episode.get("action") in ACTION_LABELS
        and finite_number(episode.get("reward")) and isinstance(episode.get("previousState"), dict)
        and all(finite_number(episode["previousState"].get(key)) for key in metrics)
    ]
    if not usable:
        raise ValueError("No usable outcome episodes.")

    result = copy.deepcopy(model)
    # Recall features are built without memory so an episode never retrieves itself.
    feature_model = copy.deepcopy(model)
    feature_model["memory"] = []
    engine = AIEngine(feature_model)
    examples = []
    for episode in usable:
        engine.state.update(cast(Any, {key: episode["previousState"][key] for key in metrics}))
        examples.append((engine.encode_input(episode.get("input")), episode["action"], episode["reward"]))
    mean_reward = sum(reward for _, _, reward in examples) / len(examples)

    random = Random(seed)
    network = _network_from_model(result)
    for _ in range(epochs):
        for index in range(len(examples) - 1, 0, -1):
            swap_index = int(random.next() * (index + 1))
            examples[index], examples[swap_index] = examples[swap_index], examples[index]
        for inputs, action, reward in examples:
            targets = array("f", [0]) * network.output_size
            targets[ACTION_LABELS.index(action)] = 1
            network.learn(
                inputs, targets, learning_rate * (reward - mean_reward),
                loss="cross_entropy", grad_clip=ACTION_GRAD_CLIP,
            )
    result["network"]["trainingMethod"] = "outcome-policy-gradient-v1"
    result["updatedAt"] = now()
    if path is not None:
        gguf_path = os.path.splitext(os.fsdecode(path))[0] + ".F32.gguf"
        _write_model_artifacts(((path, serialize_model(result)), (gguf_path, serialize_gguf_model(result))))
    return result, {"episodes": len(examples), "mean_reward": mean_reward, "epochs": epochs}


def train_action_model_from_episodes(path, training_episodes, validation_episodes, *, test_scenarios=None, epochs=20, seed=1):
    """Train on successful caller-provided demonstrations, validated on separate episodes."""
    if not isinstance(epochs, int) or isinstance(epochs, bool) or epochs < 1:
        raise ValueError("epochs must be a positive integer.")
    if not isinstance(seed, int) or isinstance(seed, bool):
        raise ValueError("seed must be an integer.")
    if any(not isinstance(episodes, list) or not episodes for episodes in (training_episodes, validation_episodes)):
        raise ValueError("Training and validation episodes must be non-empty lists.")
    if any(not isinstance(episode, dict) for episode in training_episodes + validation_episodes):
        raise ValueError("Each episode must be an object.")
    if test_scenarios is not None and (not isinstance(test_scenarios, list) or not test_scenarios or any(not isinstance(item, dict) for item in test_scenarios)):
        raise ValueError("test_scenarios must be a non-empty list of objects.")
    splits = [training_episodes, validation_episodes] + ([test_scenarios] if test_scenarios is not None else [])
    if any("group" in episode for split in splits for episode in split):
        if any(not isinstance(episode.get("group"), str) or not episode["group"].strip() for split in splits for episode in split):
            raise ValueError("Every episode and test scenario must have a non-empty group when grouping is used.")
        groups = [set(episode["group"] for episode in split) for split in splits]
        if any(groups[first] & groups[second] for first in range(len(groups)) for second in range(first + 1, len(groups))):
            raise ValueError("Training, validation, and test groups must be distinct.")
    try:
        training_ids = {json.dumps(episode, sort_keys=True, allow_nan=False) for episode in training_episodes}
        validation_ids = {json.dumps(episode, sort_keys=True, allow_nan=False) for episode in validation_episodes}
    except (TypeError, ValueError) as error:
        raise ValueError("Episodes must contain finite JSON values.") from error
    if training_ids & validation_ids:
        raise ValueError("Training and validation episodes must be distinct.")
    def scenario_id(episode):
        return json.dumps(
            {key: episode.get(key, {} if key in ("initial_state", "goals") else None)
             for key in ("initial_state", "inputs", "objectives", "goals")},
            sort_keys=True, allow_nan=False,
        )

    if {scenario_id(episode) for episode in training_episodes} & {scenario_id(episode) for episode in validation_episodes}:
        raise ValueError("Training and validation scenarios must be distinct.")
    if test_scenarios is not None:
        if not isinstance(test_scenarios, list) or not test_scenarios or any(not isinstance(item, dict) for item in test_scenarios):
            raise ValueError("test_scenarios must be a non-empty list of objects.")
        try:
            used = {scenario_id(episode) for episode in training_episodes + validation_episodes}
            if any(scenario_id(scenario) in used for scenario in test_scenarios):
                raise ValueError("Test scenarios must be distinct from training and validation episodes.")
        except (TypeError, AttributeError) as error:
            raise ValueError("Scenarios must contain finite JSON values.") from error

    class DemonstrationEngine(AIEngine):
        demonstrated_action = None

        def decide(self, perception, workspace=None):
            rule = self.rules.select(self.state)
            if rule and (rule.get("safety", False) or rule["action"]["type"] != "observe"):
                if rule["action"]["type"] != self.demonstrated_action:
                    raise ValueError("A demonstrated action conflicts with a rule override.")
                return {"type": self.demonstrated_action, "ruleId": rule["id"]}
            return {"type": self.demonstrated_action, "ruleId": None}

    template = create_model()
    template["network"]["policyTrained"] = True
    template["network"]["featureSchema"] = "action-context-v2"

    def collect(episodes):
        examples = []
        for episode in episodes:
            if not isinstance(episode, dict):
                raise ValueError("Each episode must be an object.")
            inputs = episode.get("inputs")
            actions = episode.get("actions")
            if not isinstance(inputs, list) or not isinstance(actions, list) or len(inputs) != len(actions) or not inputs:
                raise ValueError("Episode inputs and actions must be non-empty lists of equal length.")
            if any(action not in ACTION_LABELS for action in actions):
                raise ValueError("Episode contains an unsupported action.")
            scenario = {key: episode[key] for key in ("initial_state", "inputs", "objectives", "trajectory_objectives", "goals") if key in episode}
            evaluate_action_scenarios(template, [scenario])
            model = copy.deepcopy(template)
            if "goals" in episode:
                model["goals"] = copy.deepcopy(episode["goals"])
            engine = DemonstrationEngine(model)
            engine.state.update(episode.get("initial_state", {}))
            def validate_trajectory(episode=episode, engine=engine):
                for key, bounds in (episode.get("trajectory_objectives") or {}).items():
                    if ("min" in bounds and engine.state[key] < bounds["min"]) or ("max" in bounds and engine.state[key] > bounds["max"]):
                        raise ValueError("Demonstration does not satisfy its trajectory objectives.")

            validate_trajectory()
            for input_value, action in zip(inputs, actions):
                examples.append((engine.encode_input(input_value), action))
                engine.demonstrated_action = action
                engine.step(copy.deepcopy(input_value))
                validate_trajectory()
            for key, bounds in episode["objectives"].items():
                if ("min" in bounds and engine.state[key] < bounds["min"]) or ("max" in bounds and engine.state[key] > bounds["max"]):
                    raise ValueError("Demonstration does not satisfy its final-state objectives.")
        return examples

    examples = collect(training_episodes)
    validation = collect(validation_episodes)
    random = Random(seed)
    network = TinyNetwork(random)
    best_weights = None
    best_score = (-1.0, float("-inf"))
    for epoch in range(epochs):
        for index in range(len(examples) - 1, 0, -1):
            swap_index = int(random.next() * (index + 1))
            examples[index], examples[swap_index] = examples[swap_index], examples[index]
        learning_rate = ACTION_LEARNING_RATE / (1 + ACTION_LEARNING_RATE_DECAY * epoch)
        for inputs, action in examples:
            targets = array("f", [0]) * network.output_size
            targets[ACTION_LABELS.index(action)] = 1
            network.learn(
                inputs, targets, learning_rate,
                loss="cross_entropy", weight_decay=ACTION_WEIGHT_DECAY, grad_clip=ACTION_GRAD_CLIP,
            )
        metrics = _action_policy_metrics(network, validation)
        score = (metrics["accuracy"], -metrics["cross_entropy"])
        if score > best_score:
            best_score = score
            best_weights = {key: array("f", getattr(network, key)) for key in ("weights1", "bias1", "weights2", "bias2")}
    model = create_model()
    model["randomSeed"] = random.seed
    cast(Any, model["network"]).update(best_weights or {})
    model["network"]["policyTrained"] = True
    model["network"]["trainingMethod"] = "demonstrations-v1"
    model["network"]["featureSchema"] = "action-context-v2"
    gguf_path = os.path.splitext(os.fsdecode(path))[0] + ".F32.gguf"
    report = {"validation": _action_policy_metrics(_network_from_model(model), validation)}
    if test_scenarios is not None:
        report["test_scenarios"] = evaluate_action_scenarios(model, test_scenarios)
        results = report["test_scenarios"]
        report["test_comparison"] = {
            label: {
                "scenarios": len(results[label]["scenarios"]),
                "success_rate_difference": results[label]["success_rate"] - results["rule_baseline"]["success_rate"],
                "override_rate": results[label]["override_rate"],
            }
            for label in ("prediction", "policy")
        }
    _write_model_artifacts(((path, serialize_model(model)), (gguf_path, serialize_gguf_model(model))))
    return model, report
