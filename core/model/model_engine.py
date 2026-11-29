# Copyright (c) Napol Thanarangkaun
# Licensed under the MIT License - See LICENSE file for details

import copy
import logging
import math
import time
import uuid
from array import array
from typing import Any, cast

from .model_config import CONFIG
from .model_formats import deserialize_model, serialize_model, validate_model
from .model_io import create_model
from .model_memory import MemoryStore
from .model_network import TinyNetwork
from .model_providers import (
    BiocomputationProvider,
    LLMProvider,
    QuantumProvider,
    normalize_provider_response,
)
from .model_rules import BehaviorEngine, RuleEngine
from .model_state import (
    ACTION_EFFECTS,
    ACTION_LABELS,
    DEFAULT_ACTION_EFFECT,
    FEATURE_GOAL_GAP_START,
    FEATURE_IS_USER_INPUT,
    FEATURE_MEMORY_FILL,
    FEATURE_RECALLED_ACTION_START,
    FEATURE_TEXT_HASH_END_CONTEXTUAL,
    FEATURE_TEXT_HASH_START,
    FEATURE_TEXT_LENGTH,
    create_initial_bio_signals,
    create_initial_self_model,
    create_initial_workspace,
)
from .model_types import EngineState, Goal, Model, StepResult, Workspace
from .model_utils import Random, clamp, now

logger = logging.getLogger(__name__)

DECISION_SOURCES = ("safety_rule", "rule", "goal", "prediction", "policy", "behavior")
COMPUTE_KINDS = ("biological", "quantum")
MAX_PENDING_PROPOSALS = 20


class AIEngine:
    def __init__(self, model: Model | dict[str, Any] | None = None, provider=None, *, event_callback=None):
        if event_callback is not None and not callable(event_callback):
            raise ValueError("event_callback must be callable.")
        self.model: Model = cast(Model, model) if model is not None else create_model()
        validate_model(self.model)
        self.provider = provider
        self.event_callback = event_callback
        self._proposals = {}
        self.random = Random(self.model["randomSeed"])
        stored_network = self.model["network"]
        self.network = TinyNetwork.from_arrays(
            stored_network["inputSize"],
            stored_network["hiddenSize"],
            stored_network["outputSize"],
            stored_network["weights1"],
            stored_network["bias1"],
            stored_network["weights2"],
            stored_network["bias2"],
        )
        self.policy_trained = bool(stored_network.get("policyTrained", False))
        self.memory = MemoryStore(self.model["memory"])
        self.rules = RuleEngine(self.model["rules"])
        self.behavior = BehaviorEngine(self.model["behavior"])
        self.state: EngineState = self.model["state"]
        # Older saved states may lack newer fields, so defaults are filled through an untyped view.
        loose_state = cast(dict[str, Any], self.state)
        bio_signals = loose_state.setdefault("bioSignals", create_initial_bio_signals())
        for key, value in create_initial_bio_signals().items():
            bio_signals.setdefault(key, value)
        self_model = loose_state.setdefault("selfModel", create_initial_self_model())
        for key, value in create_initial_self_model().items():
            self_model.setdefault(key, value)
        self.workspace: Workspace = loose_state.setdefault("workspace", create_initial_workspace())
        self.goals: list[Goal] = self.model["goals"]

    def _emit_event(self, event):
        if self.event_callback is not None:
            try:
                self.event_callback(event)
            except Exception:
                logger.debug("event_callback raised; ignoring.", exc_info=True)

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
        if contextual and workspace is not None:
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
        # The previous workspace is superseded by this cycle, so it is left out of the snapshot.
        state = {key: copy.deepcopy(value) for key, value in self.state.items() if key != "workspace"}
        return {"input": copy.deepcopy(input_value), "timestamp": now(), "state": state}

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
        changes = ACTION_EFFECTS.get(action["type"], DEFAULT_ACTION_EFFECT)["bio"]
        for key, change in changes.items():
            signals[key] = clamp(signals[key] + change, 0, 1)
        signals["arousal"] = clamp(
            signals["novelty"] * 0.6 + signals["stress"] * 0.4, 0, 1
        )

    def open_workspace(self, perception, persist=True) -> Workspace:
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
        workspace: Workspace = {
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

    def predict_action(self, action, workspace=None) -> dict[str, float]:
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
        observed: dict[str, float] = {key: self.state[key] for key in metrics}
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
        for key, change in ACTION_EFFECTS.get(action_type, DEFAULT_ACTION_EFFECT)["state"].items():
            self.state[key] = clamp(self.state[key] + change, CONFIG["STATE_MIN"], CONFIG["STATE_MAX"])
        self.state["curiosity"] = clamp(self.state["curiosity"], 0, 100)
        return {"action": action_type, "success": True, "timestamp": now()}

    def evaluate(self, perception, action, result):
        reward = 0
        if self.state["energy"] >= 20:
            reward += 1
        if action["type"] == "rest" and self.state["energy"] > 50:
            reward -= 0.2
        reward += ACTION_EFFECTS.get(action["type"], DEFAULT_ACTION_EFFECT)["reward"]
        return {"reward": reward, "perception": perception, "action": action, "result": result}

    def learn(self, evaluation):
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

    def _present_self(self, perception):
        return {
            "here": {"input": copy.deepcopy(perception["input"])},
            "now": {"timestamp": perception["timestamp"], "cycle": self.state["cycle"] + 1},
            "self": {
                **{key: perception["state"][key] for key in ("energy", "curiosity", "confidence", "stability", "lastAction")},
                "bioSignals": copy.deepcopy(self.state["bioSignals"]),
            },
        }

    def _broadcast(self, workspace):
        return {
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

    def _emit_decision(self, workspace, action, result):
        source = workspace.get("decisionSource")
        self._emit_event({
            "event": "decision",
            "source": source if source in DECISION_SOURCES else "unknown",
            "action": action["type"] if action["type"] in ACTION_LABELS else "other",
            "success": bool(result.get("success")),
        })

    def step(
        self,
        input_value: Any,
        provider_analysis: dict[str, Any] | None = None,
        workspace: Workspace | None = None,
    ) -> StepResult:
        # Perceive: snapshot the input, update bio signals, and open or adopt a workspace.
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
        workspace["presentSelf"] = self._present_self(perception)

        # Decide and act.
        action = self.decide(perception, workspace)
        prediction = self.predict_action(action, workspace)
        workspace["intention"] = action["type"]
        workspace["prediction"] = prediction
        result = self.execute(action)
        self.apply_action_to_bio_signals(action)

        # Evaluate, record the outcome, and learn.
        evaluation = self.evaluate(perception, action, result)
        self.update_state(evaluation)
        prediction_result = self.update_self_model(action, perception["state"], prediction)
        workspace["outcome"] = prediction_result["observed"]
        workspace["predictionError"] = prediction_result["absoluteError"]
        workspace["broadcast"] = self._broadcast(workspace)
        self.learn(evaluation)
        self.sync_model()
        self._emit_decision(workspace, action, result)
        return cast(StepResult, copy.deepcopy({
            "perception": perception,
            "interpretation": interpretation,
            "action": action,
            "prediction": prediction_result,
            "workspace": dict(workspace),
            "result": result,
            "evaluation": evaluation,
            "state": self.state,
        }))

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
        return self._compute_external(
            provider or BiocomputationProvider(), task, approval_id, idempotency_key
        )

    def compute_quantum(
        self, task, provider=None, *, approval_id, idempotency_key=None
    ):
        """Submit an explicit task to a quantum-computing service."""
        return self._compute_external(
            provider or QuantumProvider(), task, approval_id, idempotency_key
        )

    @staticmethod
    def _compute_external(provider, task, approval_id, idempotency_key):
        if not isinstance(approval_id, str) or not approval_id.strip():
            raise ValueError("A valid human approval ID is required.")
        return provider.compute(
            task,
            approval_id=approval_id,
            idempotency_key=idempotency_key,
        )

    def propose_compute(self, kind, task, reason=""):
        """Queue an external task for human review; nothing runs until run_proposal() gets an approval ID."""
        if kind not in COMPUTE_KINDS:
            raise ValueError(f"Compute kind must be one of {COMPUTE_KINDS}.")
        if not isinstance(task, dict):
            raise ValueError("Compute task must be a JSON object.")
        if not isinstance(reason, str):
            raise ValueError("Proposal reason must be a string.")
        if len(self._proposals) >= MAX_PENDING_PROPOSALS:
            raise ValueError("Too many pending compute proposals.")
        proposal = {
            "id": uuid.uuid4().hex,
            "kind": kind,
            "task": copy.deepcopy(task),
            "reason": reason[:500],
        }
        self._proposals[proposal["id"]] = proposal
        self._emit_event({"event": "compute_proposal", "outcome": "queued", "kind": kind})
        return copy.deepcopy(proposal)

    def get_proposals(self):
        return [copy.deepcopy(proposal) for proposal in self._proposals.values()]

    def discard_proposal(self, proposal_id):
        if self._proposals.pop(proposal_id, None) is None:
            raise ValueError("Unknown compute proposal.")
        self._emit_event({"event": "compute_proposal", "outcome": "discarded"})

    def run_proposal(self, proposal_id, provider=None, *, approval_id, idempotency_key=None):
        """Run a queued proposal; it stays queued if the provider fails so it can be retried."""
        proposal = self._proposals.get(proposal_id)
        if proposal is None:
            raise ValueError("Unknown compute proposal.")
        run = self.compute_biological if proposal["kind"] == "biological" else self.compute_quantum
        result = run(
            copy.deepcopy(proposal["task"]),
            provider,
            approval_id=approval_id,
            idempotency_key=idempotency_key,
        )
        self._proposals.pop(proposal_id, None)
        self._emit_event({"event": "compute_proposal", "outcome": "executed", "kind": proposal["kind"]})
        return result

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
