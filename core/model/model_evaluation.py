# Copyright (c) Napol Thanarangkaun
# Licensed under the MIT License - See LICENSE file for details

import copy
import math

from .model_action import (
    _action_policy_held_out_examples,
    _action_policy_metrics,
    _action_policy_target,
    _action_policy_validation_examples,
)
from .model_engine import AIEngine
from .model_formats import validate_model
from .model_io import load_model_file
from .model_network import TinyNetwork
from .model_state import ACTION_LABELS
from .model_utils import Random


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
