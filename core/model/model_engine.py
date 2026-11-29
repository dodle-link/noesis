# Copyright (c) Napol Thanarangkaun
# Licensed under the MIT License - See LICENSE file for details

from array import array
import copy
import math
import os
import secrets
import tempfile
import time
from typing import Any

try:
    from .model_config import CONFIG, MAGIC
    from .model_formats import (
        deserialize_model,
        serialize_gguf_model,
        serialize_model,
        validate_model,
    )
    from .model_memory import MemoryStore
    from .model_network import TinyNetwork
    from .model_providers import (
        BiocomputationProvider,
        LLMProvider,
        normalize_provider_response,
    )
    from .model_rules import BehaviorEngine, RuleEngine
    from .model_state import (
        ACTION_LABELS,
        FEATURE_GOAL_GAP_START,
        FEATURE_IS_USER_INPUT,
        FEATURE_MEMORY_FILL,
        FEATURE_RECALLED_ACTION_START,
        FEATURE_TEXT_HASH_END_CONTEXTUAL,
        FEATURE_TEXT_HASH_START,
        FEATURE_TEXT_LENGTH,
        create_initial_behavior,
        create_initial_bio_signals,
        create_initial_goals,
        create_initial_rules,
        create_initial_self_model,
        create_initial_state,
        create_initial_workspace,
    )
    from .model_utils import Random, clamp, now, random_int
    from .model_types import EngineState, StepResult, Workspace
except ImportError:  # run as a script from core/model
    from model_config import CONFIG, MAGIC
    from model_formats import (
        deserialize_model,
        serialize_gguf_model,
        serialize_model,
        validate_model,
    )
    from model_memory import MemoryStore
    from model_network import TinyNetwork
    from model_providers import (
        BiocomputationProvider,
        LLMProvider,
        normalize_provider_response,
    )
    from model_rules import BehaviorEngine, RuleEngine
    from model_state import (
        ACTION_LABELS,
        FEATURE_GOAL_GAP_START,
        FEATURE_IS_USER_INPUT,
        FEATURE_MEMORY_FILL,
        FEATURE_RECALLED_ACTION_START,
        FEATURE_TEXT_HASH_END_CONTEXTUAL,
        FEATURE_TEXT_HASH_START,
        FEATURE_TEXT_LENGTH,
        create_initial_behavior,
        create_initial_bio_signals,
        create_initial_goals,
        create_initial_rules,
        create_initial_self_model,
        create_initial_state,
        create_initial_workspace,
    )
    from model_utils import Random, clamp, now, random_int
    from model_types import EngineState, StepResult, Workspace


def create_model(seed=None):
    random = Random(seed if seed is not None else random_int(1, 0xFFFFFFFF))
    network = TinyNetwork(random)
    timestamp = now()
    return {
        "version": CONFIG["VERSION"],
        "id": list(secrets.token_bytes(16)),
        "createdAt": timestamp,
        "updatedAt": timestamp,
        "randomSeed": random.seed,
        "network": {
            "inputSize": network.input_size,
            "hiddenSize": network.hidden_size,
            "outputSize": network.output_size,
            "weights1": network.weights1,
            "bias1": network.bias1,
            "weights2": network.weights2,
            "bias2": network.bias2,
            "policyTrained": False,
            "trainingMethod": "untrained",
            "featureSchema": "action-state-text-v1",
        },
        "memory": [],
        "rules": create_initial_rules(),
        "behavior": create_initial_behavior(),
        "state": create_initial_state(),
        "goals": create_initial_goals(),
    }


def load_model_file(path: str | os.PathLike[str]) -> dict[str, Any]:
    path = os.fspath(path)
    with open(path, "rb") as model_file:
        data = model_file.read()
    if data.startswith(MAGIC):
        return deserialize_model(data)
    if os.path.splitext(path)[1].lower() != ".onnx":
        raise ValueError("Unsupported model file format.")
    try:
        import onnx
    except ImportError as error:
        raise ValueError("Loading ONNX models requires the 'onnx' package.") from error

    onnx_model = onnx.load(path)
    nodes = list(onnx_model.graph.node)
    if len(nodes) != 3 or [node.op_type for node in nodes] != ["Gemm", "Relu", "Gemm"]:
        raise ValueError("ONNX models must contain a Gemm -> Relu -> Gemm network.")
    first_gemm, relu, second_gemm = nodes
    if (
        first_gemm.output[0] != relu.input[0]
        or relu.output[0] != second_gemm.input[0]
        or len(first_gemm.input) < 2
        or len(second_gemm.input) < 2
    ):
        raise ValueError("ONNX model layers are not connected as Gemm -> Relu -> Gemm.")

    initializers = {
        initializer.name: onnx.numpy_helper.to_array(initializer)
        for initializer in onnx_model.graph.initializer
    }

    def get_gemm_parameters(node):
        attributes = {attribute.name: attribute.i for attribute in node.attribute}
        if attributes.get("transA", 0):
            raise ValueError("ONNX Gemm layers with transA are not supported.")
        try:
            weights = initializers[node.input[1]]
            weights = weights.tolist() if hasattr(weights, "tolist") else weights
            if not weights or not isinstance(weights[0], (list, tuple)):
                raise ValueError("ONNX Gemm weights must be two-dimensional.")
            weights = [list(row) for row in weights]
            if not attributes.get("transB", 0):
                weights = [list(row) for row in zip(*weights)]
            bias = initializers[node.input[2]] if len(node.input) > 2 else None
        except KeyError as error:
            raise ValueError("ONNX Gemm weights and biases must be initializers.") from error
        if not weights or not weights[0] or any(len(row) != len(weights[0]) for row in weights):
            raise ValueError("ONNX Gemm weights must be a non-empty rectangular matrix.")
        if bias is None:
            bias = [0.0] * len(weights)
        else:
            bias = bias.tolist() if hasattr(bias, "tolist") else list(bias)
        if len(bias) != len(weights):
            raise ValueError("ONNX Gemm bias dimensions do not match its weights.")
        alpha = next((attribute.f for attribute in node.attribute if attribute.name == "alpha"), 1.0)
        beta = next((attribute.f for attribute in node.attribute if attribute.name == "beta"), 1.0)
        return (
            [[value * alpha for value in row] for row in weights],
            [value * beta for value in bias],
        )

    weights1, bias1 = get_gemm_parameters(first_gemm)
    weights2, bias2 = get_gemm_parameters(second_gemm)
    if len(weights2[0]) != len(weights1):
        raise ValueError("ONNX Gemm layer dimensions do not match.")

    model = create_model()
    model["network"] = {
        "inputSize": len(weights1[0]),
        "hiddenSize": len(weights1),
        "outputSize": len(weights2),
        "weights1": array("f", (value for row in weights1 for value in row)),
        "bias1": array("f", bias1),
        "weights2": array("f", (value for row in weights2 for value in row)),
        "bias2": array("f", bias2),
    }
    return model


def merge_models(model_a, model_b, alpha=0.5):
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
    shape_keys = ("inputSize", "hiddenSize", "outputSize")
    shape_a = tuple(network_a[key] for key in shape_keys)
    shape_b = tuple(network_b[key] for key in shape_keys)

    def expected_lengths(shape):
        input_size, hidden_size, output_size = shape
        if any(not isinstance(size, int) or size <= 0 for size in shape):
            raise ValueError("Models have invalid network shapes.")
        return {
            "weights1": input_size * hidden_size,
            "bias1": hidden_size,
            "weights2": hidden_size * output_size,
            "bias2": output_size,
        }

    lengths_a = expected_lengths(shape_a)
    lengths_b = expected_lengths(shape_b)
    for key in lengths_a:
        if len(network_a[key]) != lengths_a[key] or len(network_b[key]) != lengths_b[key]:
            raise ValueError(f"Models have invalid {key} array lengths.")

    merged = copy.deepcopy(model_a)
    merged["id"] = list(secrets.token_bytes(16))
    merged["createdAt"] = now()
    merged["updatedAt"] = merged["createdAt"]
    for key, size in zip(shape_keys, shape_b):
        merged["network"][key] = size

    input_size, hidden_size, output_size = shape_b
    adapted_a = {}
    for key, rows_a, columns_a, rows_b, columns_b in (
        ("weights1", shape_a[1], shape_a[0], hidden_size, input_size),
        ("weights2", shape_a[2], shape_a[1], output_size, hidden_size),
    ):
        values = list(network_b[key])
        source = network_a[key]
        for row in range(min(rows_a, rows_b)):
            for column in range(min(columns_a, columns_b)):
                values[row * columns_b + column] = source[row * columns_a + column]
        adapted_a[key] = values

    for key, source_size, target_size in (
        ("bias1", shape_a[1], hidden_size),
        ("bias2", shape_a[2], output_size),
    ):
        values = list(network_b[key])
        values[: min(source_size, target_size)] = network_a[key][: min(source_size, target_size)]
        adapted_a[key] = values

    for key, expected_length in lengths_b.items():
        values_a = adapted_a[key]
        values_b = network_b[key]
        merged["network"][key] = array(
            "f",
            ((1 - alpha) * value_a + alpha * value_b for value_a, value_b in zip(values_a, values_b)),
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


def _write_model_artifacts(artifacts):
    staged = []
    try:
        for path, data in artifacts:
            path = os.fsdecode(os.fspath(path))
            directory = os.path.dirname(os.path.abspath(path))
            prefix = f".{os.path.basename(path)}."
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=directory, prefix=prefix, suffix=".tmp", delete=False
            ) as temporary_file:
                staged.append((temporary_file.name, path))
                temporary_file.write(data)
        for temporary_path, path in staged:
            os.replace(temporary_path, path)
    finally:
        for temporary_path, _ in staged:
            try:
                os.unlink(temporary_path)
            except FileNotFoundError:
                pass


def create_model_file(path, seed=None):
    model = create_model(seed)
    _write_model_artifacts(((path, serialize_model(model)),))
    return model


def create_gguf_model_file(path, model):
    _write_model_artifacts(((path, serialize_gguf_model(model)),))


class AIEngine:
    def __init__(self, model=None, provider=None, *, event_callback=None):
        if event_callback is not None and not callable(event_callback):
            raise ValueError("event_callback must be callable.")
        self.model = model if model is not None else create_model()
        validate_model(self.model)
        self.provider = provider
        self.event_callback = event_callback
        self.random = Random(self.model["randomSeed"])
        stored_network = self.model["network"]
        self.network = TinyNetwork(self.random)
        self.network.input_size = stored_network["inputSize"]
        self.network.hidden_size = stored_network["hiddenSize"]
        self.network.output_size = stored_network["outputSize"]
        self.network.weights1 = stored_network["weights1"]
        self.network.bias1 = stored_network["bias1"]
        self.network.weights2 = stored_network["weights2"]
        self.network.bias2 = stored_network["bias2"]
        self.policy_trained = bool(stored_network.get("policyTrained", False))
        self.memory = MemoryStore(self.model["memory"])
        self.rules = RuleEngine(self.model["rules"])
        self.behavior = BehaviorEngine(self.model["behavior"])
        self.state = self.model["state"]
        bio_signals = self.state.setdefault("bioSignals", create_initial_bio_signals())
        for key, value in create_initial_bio_signals().items():
            bio_signals.setdefault(key, value)
        self_model = self.state.setdefault("selfModel", create_initial_self_model())
        for key, value in create_initial_self_model().items():
            self_model.setdefault(key, value)
        self.workspace = self.state.setdefault("workspace", create_initial_workspace())
        self.goals = self.model["goals"]

    def _emit_event(self, event):
        if self.event_callback is not None:
            try:
                self.event_callback(event)
            except Exception:
                pass

    def encode_input(self, input_value, workspace=None):
        vector = array("f", [0]) * self.network.input_size
        contextual = self.model["network"].get("featureSchema") == "action-context-v2"
        if contextual and workspace is None:
            workspace = self.open_workspace(self.observe(input_value), persist=False)
        state_features = (
            self.state["energy"] / 100,
            self.state["curiosity"] / 100,
            self.state["confidence"] / 100,
            self.state["stability"] / 100,
        )
        for index, value in enumerate(state_features[: len(vector)]):
            vector[index] = value
        if isinstance(input_value, dict):
            value = input_value.get("value")
            if isinstance(value, str) and len(vector) > FEATURE_TEXT_LENGTH:
                vector[FEATURE_TEXT_LENGTH] = min(len(value) / 100, 1)
                feature_start = FEATURE_TEXT_HASH_START
                feature_end = FEATURE_TEXT_HASH_END_CONTEXTUAL if contextual else len(vector)
                feature_count = feature_end - feature_start
                if feature_count > 0:
                    for token in value.lower().split():
                        token_hash = 2166136261
                        for byte in token.encode("utf-8"):
                            token_hash = ((token_hash ^ byte) * 16777619) & 0xFFFFFFFF
                        bucket = token_hash % feature_count
                        sign = 1 if token_hash & 0x80000000 else -1
                        vector[feature_start + bucket] += sign
                    feature_values = vector[feature_start:feature_end]
                    magnitude = max((abs(value) for value in feature_values), default=0)
                    if magnitude > 1:
                        for index in range(feature_start, feature_end):
                            vector[index] /= magnitude
            if input_value.get("type") == "user_input" and len(vector) > FEATURE_IS_USER_INPUT:
                vector[FEATURE_IS_USER_INPUT] = 1
        if len(vector) > FEATURE_MEMORY_FILL:
            vector[FEATURE_MEMORY_FILL] = min(len(self.memory.items) / CONFIG["MEMORY_LIMIT"], 1)
        if contextual:
            goal = next((goal for goal in self.goals if goal.get("id") == workspace.get("goal")), None)
            if goal:
                for index, key in enumerate(("energy", "curiosity", "confidence"), FEATURE_GOAL_GAP_START):
                    target = goal.get("target", {}).get(key + "Min", goal.get("target", {}).get(key, self.state[key]))
                    vector[index] = clamp((target - self.state[key]) / 100, 0, 1)
            for match in workspace.get("memories", []):
                action = match["episode"].get("action")
                if action in ACTION_LABELS:
                    index = FEATURE_RECALLED_ACTION_START + ACTION_LABELS.index(action)
                    vector[index] = max(vector[index], match["relevance"])
        return vector

    def observe(self, input_value):
        return {"input": copy.deepcopy(input_value), "timestamp": now(), "state": copy.deepcopy(self.state)}

    def interpret(self, perception, input_vector=None):
        if input_vector is None:
            input_vector = self.encode_input(perception["input"])
        return self.network.forward(input_vector)

    def sense_bio_signals(self, input_value):
        signals = self.state["bioSignals"]
        input_type = input_value.get("type") if isinstance(input_value, dict) else None
        signals["novelty"] = clamp(
            signals["novelty"] * 0.8 + (0.3 if input_type == "user_input" else 0.05),
            0,
            1,
        )
        signals["stress"] = clamp(
            signals["stress"] * 0.9 + (0.15 if self.state["energy"] < 20 else 0),
            0,
            1,
        )
        signals["recovery"] = clamp(
            signals["recovery"] * 0.9 + (0.1 if self.state["energy"] >= 50 else 0),
            0,
            1,
        )
        signals["arousal"] = clamp(
            signals["novelty"] * 0.6 + signals["stress"] * 0.4, 0, 1
        )

    def apply_action_to_bio_signals(self, action):
        signals = self.state["bioSignals"]
        if action["type"] == "rest":
            changes = {"stress": -0.15, "recovery": 0.2, "novelty": -0.1}
        elif action["type"] == "explore":
            changes = {"stress": 0.1, "recovery": -0.1, "novelty": 0.15}
        elif action["type"] == "learn":
            changes = {"stress": 0.03, "recovery": -0.05, "novelty": -0.05}
        else:
            changes = {"stress": 0, "recovery": 0, "novelty": -0.02}
        for key, change in changes.items():
            signals[key] = clamp(signals[key] + change, 0, 1)
        signals["arousal"] = clamp(
            signals["novelty"] * 0.6 + signals["stress"] * 0.4, 0, 1
        )

    def open_workspace(self, perception, persist=True):
        input_value = perception["input"]
        focus = input_value.get("type", "input") if isinstance(input_value, dict) else "input"
        salient_goal = None
        highest_score = 0
        for goal in self.goals:
            target = goal.get("target", {})
            deficit = max(
                (
                    value - self.state.get(key[:-3] if key.endswith("Min") else key, value)
                    for key, value in target.items()
                    if isinstance(value, (int, float))
                ),
                default=0,
            )
            score = goal.get("priority", 0) * clamp(deficit / 100, 0, 1)
            if score > highest_score:
                highest_score = score
                salient_goal = goal.get("id")
        workspace = {
            "version": 2,
            "cycle": self.state["cycle"] + 1,
            "focus": focus,
            "externalInput": copy.deepcopy(input_value),
            "internalState": {
                key: self.state[key]
                for key in ("energy", "curiosity", "confidence", "stability")
            },
            "providerAnalysis": None,
            "goal": salient_goal,
            "intention": None,
            "prediction": None,
            "outcome": None,
            "predictionError": 0.0,
            "memories": self.memory.recall(input_value),
            "broadcast": {},
        }
        if persist:
            self.workspace = workspace
            self.state["workspace"] = workspace
        return workspace

    def decide(self, perception, workspace=None):
        def selected(action_type, rule_id, source):
            if workspace is not None:
                workspace["decisionSource"] = source
            return {"type": action_type, "ruleId": rule_id}

        rule = self.rules.select(self.state)
        if rule and rule.get("safety", False):
            return selected(rule["action"]["type"], rule["id"], "safety_rule")
        default_action = rule is None or rule["action"]["type"] == "observe"
        signals = self.state["bioSignals"]
        if workspace and default_action and signals["stress"] < 0.75 and signals["recovery"] > 0.1:
            predicted_action = self.select_predicted_action(workspace)
            if predicted_action is not None:
                return selected(predicted_action, None, "prediction")
            if workspace.get("goal") == "learn":
                return selected("learn", None, "goal")
            if workspace.get("goal") == "explore" and signals["novelty"] >= 0.7:
                return selected("explore", None, "goal")
        if rule and rule["action"]["type"] != "observe":
            return selected(rule["action"]["type"], rule["id"], "rule")
        if self.policy_trained and self.network.output_size >= len(ACTION_LABELS):
            return selected(self._policy_action(perception), None, "policy")
        if rule:
            return selected(rule["action"]["type"], rule["id"], "rule")
        return selected(self.behavior.run(self.state), None, "behavior")

    def select_predicted_action(self, workspace=None):
        best_action = None
        best_score = 0.0
        if workspace is not None:
            workspace["candidates"] = []
        for action_type in ACTION_LABELS:
            action_model = self.state["selfModel"]["actions"].get(action_type, {})
            count = action_model.get("count", 0)
            if count <= 0:
                continue
            prediction = self.predict_action({"type": action_type}, workspace)
            if prediction["energy"] < 20:
                continue
            score = 0.0
            for goal in self.goals:
                for key, target in goal.get("target", {}).items():
                    state_key = key[:-3] if key.endswith("Min") else key
                    if state_key not in prediction:
                        continue
                    before = max(0, target - self.state[state_key])
                    after = max(0, target - prediction[state_key])
                    score += goal.get("priority", 0) * (before - after)
            score *= count / (count + 1)
            if workspace is not None:
                workspace["candidates"].append({
                    "action": action_type, "prediction": prediction,
                    "observations": count, "uncertainty": 1 / (count + 1),
                    "goalScore": score,
                })
            if score > best_score:
                best_action = action_type
                best_score = score
        return best_action

    def _policy_action(self, perception):
        outputs = self.network.forward(self.encode_input(perception["input"], self.workspace))["output"]
        return ACTION_LABELS[max(range(len(ACTION_LABELS)), key=lambda index: outputs[index])]

    def predict_action(self, action, workspace=None):
        action_model = self.state["selfModel"]["actions"].get(action["type"], {})
        mean_delta = action_model.get("meanDelta", {})
        metrics = ("energy", "curiosity", "confidence")
        episodes = []
        for match in (workspace or {}).get("memories", []):
            episode = match["episode"]
            previous = episode.get("previousState")
            outcome = episode.get("outcome")
            if episode.get("action") != action["type"] or not isinstance(previous, dict) or not isinstance(outcome, dict):
                continue
            if all(
                isinstance(values.get(key), (int, float))
                and not isinstance(values[key], bool)
                and math.isfinite(values[key])
                for values in (previous, outcome) for key in metrics
            ):
                episodes.append(episode)
        if episodes:
            mean_delta = {
                key: sum(episode["outcome"][key] - episode["previousState"][key]
                         for episode in episodes) / len(episodes)
                for key in metrics
            }
        return {
            key: clamp(self.state[key] + mean_delta.get(key, 0), 0, 100)
            for key in metrics
        }

    def update_self_model(self, action, previous_state, prediction):
        metrics = ("energy", "curiosity", "confidence")
        observed = {key: self.state[key] for key in metrics}
        error = sum(abs(prediction[key] - observed[key]) for key in metrics) / len(metrics)
        self_model = self.state["selfModel"]
        action_model = self_model["actions"].setdefault(
            action["type"], {"count": 0, "meanDelta": {key: 0.0 for key in metrics}}
        )
        action_model["count"] += 1
        for key in metrics:
            delta = observed[key] - previous_state[key]
            mean_delta = action_model["meanDelta"]
            mean_delta[key] += (delta - mean_delta[key]) / action_model["count"]

        self_model["predictionCount"] += 1
        count = self_model["predictionCount"]
        self_model["meanAbsoluteError"] += (error - self_model["meanAbsoluteError"]) / count
        self_model["lastPrediction"] = {"action": action["type"], "state": prediction}
        self_model["lastOutcome"] = {"action": action["type"], "state": observed}
        self_model["lastError"] = error
        return {"predicted": prediction, "observed": observed, "absoluteError": error}

    def execute(self, action):
        action_type = action["type"]
        if action_type == "rest":
            self.state["energy"] = clamp(self.state["energy"] + 10, CONFIG["STATE_MIN"], CONFIG["STATE_MAX"])
            self.state["curiosity"] = clamp(self.state["curiosity"] - 2, 0, 100)
        elif action_type == "explore":
            self.state["energy"] = clamp(self.state["energy"] - 8, CONFIG["STATE_MIN"], CONFIG["STATE_MAX"])
            self.state["curiosity"] = clamp(self.state["curiosity"] - 10, 0, 100)
        elif action_type == "learn":
            self.state["energy"] = clamp(self.state["energy"] - 3, CONFIG["STATE_MIN"], CONFIG["STATE_MAX"])
            self.state["confidence"] = clamp(self.state["confidence"] + 5, 0, 100)
        else:
            self.state["energy"] = clamp(self.state["energy"] - 1, CONFIG["STATE_MIN"], CONFIG["STATE_MAX"])
        self.state["curiosity"] = clamp(self.state["curiosity"], 0, 100)
        return {"action": action_type, "success": True, "timestamp": now()}

    def evaluate(self, perception, action, result):
        reward = 0
        if self.state["energy"] >= 20:
            reward += 1
        if action["type"] == "rest" and self.state["energy"] > 50:
            reward -= 0.2
        if action["type"] == "explore":
            reward += 0.5
        return {"reward": reward, "perception": perception, "action": action, "result": result}

    def learn(self, evaluation, input_vector=None):
        action = evaluation["action"]
        if action["ruleId"]:
            self.rules.reward(action["ruleId"], evaluation["reward"])
        self.memory.add(
            {
                "input": evaluation["perception"]["input"],
                "action": action["type"],
                "result": evaluation["result"],
                "reward": evaluation["reward"],
                "importance": abs(evaluation["reward"]) * 50 + 50,
                "previousState": {
                    key: evaluation["perception"]["state"][key]
                    for key in ("energy", "curiosity", "confidence")
                },
                "prediction": self.workspace["prediction"],
                "outcome": self.workspace["outcome"],
            }
        )
        if self.random.next() < 0.05:
            self.behavior.mutate(self.random)
        self.rules.evolve()

    def update_state(self, evaluation):
        self.state["lastAction"] = evaluation["action"]["type"]
        self.state["lastReward"] = evaluation["reward"]
        self.state["cycle"] += 1
        self.state["updatedAt"] = now()
        self.state["curiosity"] += 1 if evaluation["reward"] > 0 else -1
        self.state["curiosity"] = clamp(self.state["curiosity"], 0, 100)

    def step(
        self,
        input_value: Any,
        provider_analysis: dict[str, Any] | None = None,
        workspace: Workspace | None = None,
    ) -> StepResult:
        perception = self.observe(input_value)
        self.sense_bio_signals(input_value)
        if workspace is None:
            workspace = self.open_workspace(perception)
        else:
            workspace = copy.deepcopy(workspace)
            self.workspace = workspace
            self.state["workspace"] = workspace
        input_vector = self.encode_input(perception["input"], workspace)
        interpretation = self.interpret(perception, input_vector)
        workspace["providerAnalysis"] = copy.deepcopy(provider_analysis)
        workspace["internalState"]["bioSignals"] = copy.deepcopy(self.state["bioSignals"])
        workspace["presentSelf"] = {
            "here": {"input": copy.deepcopy(perception["input"])},
            "now": {"timestamp": perception["timestamp"], "cycle": self.state["cycle"] + 1},
            "self": {
                **{key: perception["state"][key] for key in ("energy", "curiosity", "confidence", "stability", "lastAction")},
                "bioSignals": copy.deepcopy(self.state["bioSignals"]),
            },
        }
        action = self.decide(perception, workspace)
        prediction = self.predict_action(action, workspace)
        workspace["intention"] = action["type"]
        workspace["prediction"] = prediction
        result = self.execute(action)
        self.apply_action_to_bio_signals(action)
        evaluation = self.evaluate(perception, action, result)
        self.update_state(evaluation)
        prediction_result = self.update_self_model(action, perception["state"], prediction)
        workspace["outcome"] = prediction_result["observed"]
        workspace["predictionError"] = prediction_result["absoluteError"]
        workspace["broadcast"] = {
            "externalInput": workspace["externalInput"],
            "internalState": workspace["internalState"],
            "presentSelf": workspace["presentSelf"],
            "providerAnalysis": workspace["providerAnalysis"],
            "goal": workspace["goal"],
            "intention": workspace["intention"],
            "decisionSource": workspace.get("decisionSource"),
            "prediction": workspace["prediction"],
            "outcome": workspace["outcome"],
            "predictionError": workspace["predictionError"],
            "memories": workspace["memories"],
            "candidates": workspace.get("candidates", []),
            "bioSignals": copy.deepcopy(self.state["bioSignals"]),
        }
        self.learn(evaluation, input_vector)
        self.sync_model()
        self._emit_event({
            "event": "decision",
            "source": workspace.get("decisionSource") if workspace.get("decisionSource") in ("safety_rule", "rule", "goal", "prediction", "policy", "behavior") else "unknown",
            "action": action["type"] if action["type"] in ACTION_LABELS else "other",
            "success": bool(result.get("success")),
        })
        return copy.deepcopy({
            "perception": perception,
            "interpretation": interpretation,
            "action": action,
            "prediction": prediction_result,
            "workspace": dict(workspace),
            "result": result,
            "evaluation": evaluation,
            "state": self.state,
        })

    def respond(self, input_value, provider=None, *, context_filter=None):
        """Generate a provider reply, then run one local engine step."""
        active_provider = provider or self.provider or LLMProvider()
        workspace = self.open_workspace(self.observe(input_value), persist=False)
        provider_context = {
            "user_input": copy.deepcopy(input_value),
            "state": {key: self.state[key] for key in ("energy", "curiosity", "confidence", "stability")},
            "memories": [],
        }
        if context_filter is not None:
            full_state = copy.deepcopy(self.state)
            full_state["workspace"] = copy.deepcopy(workspace)
            provider_context = context_filter({
                "user_input": copy.deepcopy(input_value),
                "state": full_state,
                "memories": [copy.deepcopy(match["episode"]) for match in workspace["memories"]],
            })
            if not isinstance(provider_context, dict) or set(provider_context) != {"user_input", "state", "memories"}:
                raise ValueError("context_filter must return user_input, state, and memories.")
        started = time.monotonic()
        try:
            if hasattr(active_provider, "generate_with_analysis"):
                provider_response = active_provider.generate_with_analysis(**provider_context)
            else:
                provider_response = active_provider.generate(**provider_context)
            normalized = normalize_provider_response(provider_response)
        except Exception:
            self._emit_event({"event": "provider", "outcome": "error", "duration_seconds": time.monotonic() - started})
            raise
        self._emit_event({"event": "provider", "outcome": "success", "duration_seconds": time.monotonic() - started})
        result = self.step(input_value, provider_analysis=normalized["analysis"], workspace=workspace)
        result["reply"] = normalized["reply"]
        return result

    def compute_biological(
        self, task, provider=None, *, approval_id, idempotency_key=None
    ):
        """Submit an explicit task to a biological-computation service."""
        if not isinstance(approval_id, str) or not approval_id.strip():
            raise ValueError("A valid human approval ID is required.")
        active_provider = provider or BiocomputationProvider()
        return active_provider.compute(
            task,
            approval_id=approval_id,
            idempotency_key=idempotency_key,
        )

    def sync_model(self):
        self.model["updatedAt"] = now()
        self.model["randomSeed"] = self.random.seed
        network = self.model["network"]
        network["weights1"] = self.network.weights1
        network["bias1"] = self.network.bias1
        network["weights2"] = self.network.weights2
        network["bias2"] = self.network.bias2
        self.model["memory"] = self.memory.items
        self.model["rules"] = self.rules.rules
        self.model["behavior"] = self.behavior.program
        self.model["state"] = self.state

    def export_model(self) -> bytes:
        self.sync_model()
        return serialize_model(self.model)

    @classmethod
    def import_model(cls, buffer):
        return cls(deserialize_model(buffer))

    def get_state(self) -> EngineState:
        return self.state

    def get_memory(self):
        return self.memory.items

    def get_rules(self):
        return self.rules.rules

    def get_behavior(self):
        return self.behavior.program
