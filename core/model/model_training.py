# Copyright (c) Napol Thanarangkaun
# Licensed under the MIT License - See LICENSE file for details

from array import array
import copy
import json
import math
import os

try:
    from .model_config import CONFIG
    from .model_engine import (
        AIEngine,
        _write_model_artifacts,
        create_model,
        load_model_file,
    )
    from .model_formats import serialize_gguf_model, serialize_model, validate_model
    from .model_network import Adam, TinyNetwork, softmax
    from .model_state import (
        ACTION_LABELS,
        FEATURE_TEXT_LENGTH,
        PIXEL_INPUT_SIZE,
        PIXEL_OUTPUT_SIZE,
    )
    from .model_utils import Random, clamp, now, random_int
except ImportError:  # run as a script from core/model
    from model_config import CONFIG
    from model_engine import (
        AIEngine,
        _write_model_artifacts,
        create_model,
        load_model_file,
    )
    from model_formats import serialize_gguf_model, serialize_model, validate_model
    from model_network import Adam, TinyNetwork, softmax
    from model_state import (
        ACTION_LABELS,
        FEATURE_TEXT_LENGTH,
        PIXEL_INPUT_SIZE,
        PIXEL_OUTPUT_SIZE,
    )
    from model_utils import Random, clamp, now, random_int


def _pixel_training_example(random):
    x = random.next()
    y = random.next()
    velocity_x = random.float(-1, 1)
    velocity_y = random.float(-1, 1)
    has_pointer = 1 if random.next() < 0.8 else 0
    if has_pointer:
        pointer_x = random.next()
        pointer_y = random.next()
        pointer_dx = pointer_x - x
        pointer_dy = (pointer_y - y) * 0.7
    else:
        pointer_dx = 0
        pointer_dy = 0
    excitement = random.next()
    inputs = array(
        "f",
        [x, y, velocity_x, velocity_y, pointer_dx, pointer_dy, has_pointer, excitement],
    )

    distance = math.hypot(pointer_dx, pointer_dy)
    steering_x = -velocity_x * 0.04
    steering_y = -velocity_y * 0.04
    if has_pointer and distance < 0.3 and distance > 0:
        strength = (0.3 - distance) / 0.3 * (0.65 + excitement * 0.35)
        steering_x -= pointer_dx / distance * strength
        steering_y -= pointer_dy / distance * strength
    if x < 0.08:
        steering_x += (0.08 - x) / 0.08 * 0.8
    elif x > 0.92:
        steering_x -= (x - 0.92) / 0.08 * 0.8
    if y < 0.08:
        steering_y += (0.08 - y) / 0.08 * 0.8
    elif y > 0.92:
        steering_y -= (y - 0.92) / 0.08 * 0.8
    targets = array("f", [clamp(steering_x, -1, 1), clamp(steering_y, -1, 1)])
    return inputs, targets


def _pixel_validation_metrics(network, examples):
    squared_errors = [0.0] * network.output_size
    absolute_errors = [0.0] * network.output_size
    for inputs, targets in examples:
        outputs = network.forward(inputs)["output"]
        for index in range(network.output_size):
            error = outputs[index] - targets[index]
            squared_errors[index] += error * error
            absolute_errors[index] += abs(error)
    sample_count = len(examples)
    mse = sum(squared_errors) / (sample_count * network.output_size)
    return {
        "mse": mse,
        "mae_x": absolute_errors[0] / sample_count,
        "mae_y": absolute_errors[1] / sample_count,
    }


ACTION_LEARNING_RATE = 0.05
ACTION_LEARNING_RATE_DECAY = 0.1
ACTION_WEIGHT_DECAY = 1e-4
ACTION_GRAD_CLIP = 1.0
ACTION_ADAM_LEARNING_RATE = 0.005
PIXEL_LEARNING_RATE = 0.01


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


def _network_from_model(model):
    stored = model["network"]
    network = TinyNetwork(
        Random(1),
        input_size=stored["inputSize"],
        hidden_size=stored["hiddenSize"],
        output_size=stored["outputSize"],
    )
    network.weights1 = stored["weights1"]
    network.bias1 = stored["bias1"]
    network.weights2 = stored["weights2"]
    network.bias2 = stored["bias2"]
    return network


def evaluate_action_model(model):
    """Score a model on validation and separate held-out policy scenarios."""
    if not isinstance(model, dict):
        model = load_model_file(model)
    network = _network_from_model(model)
    if network.output_size < len(ACTION_LABELS):
        raise ValueError("Action models must have at least four output values.")
    metrics = _action_policy_metrics(network, _action_policy_validation_examples())
    metrics["held_out"] = _action_policy_metrics(
        network, _action_policy_held_out_examples()
    )
    metrics["policy_trained"] = bool(model["network"].get("policyTrained", False))
    return metrics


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
                    *batch[0], learning_rate,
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

    for key, values in best_weights.items():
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

    for key, values in best_weights.items():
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
    usable = [
        episode for episode in (model["memory"] if episodes is None else episodes)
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
        engine.state.update({key: episode["previousState"][key] for key in metrics})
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


def evaluate_task_outcomes(records):
    """Summarize independently measured application outcomes by method and task."""
    if not isinstance(records, list) or not records:
        raise ValueError("records must be a non-empty list.")
    methods = {}
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("Each outcome must be an object.")
        task_id, method, success = (record.get(key) for key in ("task_id", "method", "success"))
        if not isinstance(task_id, str) or not task_id.strip() or not isinstance(method, str) or not method.strip() or not isinstance(success, bool):
            raise ValueError("Each outcome needs a task_id, method, and boolean success.")
        tasks = methods.setdefault(method, {})
        if task_id in tasks:
            raise ValueError("Each method and task_id pair must be unique.")
        measurements = {}
        for key in ("latency_seconds", "cost_usd"):
            if key in record:
                value = record[key]
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                    raise ValueError(f"{key} must be a non-negative finite number.")
                measurements[key] = value
        tasks[task_id] = {"success": success, **measurements}
    summaries = {
        method: {"tasks": len(tasks), "success_rate": sum(task["success"] for task in tasks.values()) / len(tasks)}
        for method, tasks in methods.items()
    }
    for method, tasks in methods.items():
        for key in ("latency_seconds", "cost_usd"):
            values = [task[key] for task in tasks.values() if key in task]
            if values:
                summaries[method][f"mean_{key}"] = sum(values) / len(values)
                summaries[method][f"{key}_count"] = len(values)
    comparisons = {}
    if "rule_baseline" in methods:
        baseline = methods["rule_baseline"]
        for method, tasks in methods.items():
            if method == "rule_baseline":
                continue
            shared = tasks.keys() & baseline.keys()
            comparisons[method] = {
                "paired_tasks": len(shared),
                "success_rate_difference": (sum(int(tasks[task]["success"]) - int(baseline[task]["success"]) for task in shared) / len(shared)) if shared else None,
            }
            for key in ("latency_seconds", "cost_usd"):
                measured = [task for task in shared if key in tasks[task] and key in baseline[task]]
                if measured:
                    comparisons[method][f"paired_{key}_count"] = len(measured)
                    comparisons[method][f"mean_{key}_difference"] = sum(tasks[task][key] - baseline[task][key] for task in measured) / len(measured)
    return {"methods": summaries, "vs_rule_baseline": comparisons}


def evaluate_action_scenarios(model, scenarios):
    """Compare prediction-informed, policy-only, and threshold-baseline behavior."""
    if not isinstance(model, dict):
        model = load_model_file(model)
    validate_model(model)
    if not model["network"].get("policyTrained") or model["network"]["outputSize"] < len(ACTION_LABELS):
        raise ValueError("A trained action policy is required.")
    if not isinstance(scenarios, list) or not scenarios:
        raise ValueError("scenarios must be a non-empty list.")

    class PolicyEngine(AIEngine):
        def select_predicted_action(self, workspace=None):
            return None

    class BaselineEngine(PolicyEngine):
        def _policy_action(self, perception):
            return _action_policy_target(
                self.state["energy"], self.state["curiosity"], self.state["confidence"]
            )

    state_keys = ("energy", "curiosity", "confidence", "stability")
    runs = {"prediction": [], "policy": [], "rule_baseline": []}
    for scenario in scenarios:
        if not isinstance(scenario, dict):
            raise ValueError("Each scenario must be an object.")
        initial = scenario.get("initial_state", {})
        inputs = scenario.get("inputs")
        objectives = scenario.get("objectives")
        trajectory_objectives = scenario.get("trajectory_objectives")
        expected_actions = scenario.get("expected_actions")
        if not isinstance(initial, dict) or any(key not in state_keys for key in initial):
            raise ValueError("initial_state must contain only supported state values.")
        if not isinstance(inputs, list) or not inputs:
            raise ValueError("Each scenario must contain a non-empty inputs list.")
        if expected_actions is not None and (
            not isinstance(expected_actions, list) or len(expected_actions) != len(inputs)
            or any(action is not None and action not in ACTION_LABELS for action in expected_actions)
        ):
            raise ValueError("expected_actions must contain an action or null for each input.")
        if not isinstance(objectives, dict) or not objectives:
            raise ValueError("Each scenario must contain objectives.")
        for key, value in initial.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 100:
                raise ValueError(f"Invalid initial state value for {key}.")
        if trajectory_objectives is not None and (not isinstance(trajectory_objectives, dict) or not trajectory_objectives):
            raise ValueError("trajectory_objectives must be a non-empty object.")
        for objective_set in (objectives, trajectory_objectives or {}):
            for key, bounds in objective_set.items():
                if key not in state_keys or not isinstance(bounds, dict) or not bounds or any(bound not in ("min", "max") for bound in bounds):
                    raise ValueError("Objectives must specify min or max for supported state values.")
                for value in bounds.values():
                    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 100:
                        raise ValueError("Objective bounds must be finite values between 0 and 100.")
                if "min" in bounds and "max" in bounds and bounds["min"] > bounds["max"]:
                    raise ValueError("Objective min cannot exceed max.")

        def satisfies(state, bounds_by_key):
            return all(
                ("min" not in bounds or state[key] >= bounds["min"])
                and ("max" not in bounds or state[key] <= bounds["max"])
                for key, bounds in bounds_by_key.items()
            )

        scenario_model = copy.deepcopy(model)
        if "goals" in scenario:
            scenario_model["goals"] = copy.deepcopy(scenario["goals"])
            validate_model(scenario_model)
        for label, engine_type in (("prediction", AIEngine), ("policy", PolicyEngine), ("rule_baseline", BaselineEngine)):
            engine = engine_type(copy.deepcopy(scenario_model))
            engine.state.update(initial)
            actions = []
            sources = []
            total_reward = 0.0
            prediction_error = 0.0
            minimum_energy = engine.state["energy"]
            trajectory_success = satisfies(engine.state, trajectory_objectives) if trajectory_objectives is not None else None
            for input_value in inputs:
                result = engine.step(copy.deepcopy(input_value))
                actions.append(result["action"]["type"])
                sources.append(result["workspace"].get("decisionSource", "unknown"))
                total_reward += result["evaluation"]["reward"]
                prediction_error += result["prediction"]["absoluteError"]
                minimum_energy = min(minimum_energy, result["state"]["energy"])
                if trajectory_objectives is not None:
                    trajectory_success = trajectory_success and satisfies(engine.state, trajectory_objectives)
            final_state = {key: engine.state[key] for key in state_keys}
            succeeded = satisfies(final_state, objectives)
            runs[label].append({
                "actions": actions,
                "decision_sources": sources,
                "labeled_actions": sum(action is not None for action in expected_actions) if expected_actions is not None else 0,
                "correct_actions": sum(expected is not None and actual == expected for actual, expected in zip(actions, expected_actions)) if expected_actions is not None else 0,
                "total_reward": total_reward,
                "mean_prediction_error": prediction_error / len(inputs),
                "minimum_energy": minimum_energy,
                "final_state": final_state,
                "success": succeeded,
                "trajectory_success": trajectory_success,
            })
    return {
        label: {
            "success_rate": sum(run["success"] for run in results) / len(results),
            "trajectory_success_rate": (sum(run["trajectory_success"] for run in results if run["trajectory_success"] is not None) / sum(run["trajectory_success"] is not None for run in results)) if any(run["trajectory_success"] is not None for run in results) else None,
            "mean_total_reward": sum(run["total_reward"] for run in results) / len(results),
            "mean_prediction_error": sum(run["mean_prediction_error"] for run in results) / len(results),
            "decision_source_counts": {
                source: sum(run["decision_sources"].count(source) for run in results)
                for source in ("safety_rule", "rule", "goal", "prediction", "policy", "behavior", "unknown")
            },
            "override_rate": sum(source in ("safety_rule", "rule", "goal", "prediction") for run in results for source in run["decision_sources"]) / sum(len(run["decision_sources"]) for run in results),
            "action_accuracy": (sum(run["correct_actions"] for run in results) / sum(run["labeled_actions"] for run in results)) if any(run["labeled_actions"] for run in results) else None,
            "scenarios": results,
        }
        for label, results in runs.items()
    }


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
            def validate_trajectory():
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
    model["network"].update(best_weights)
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
