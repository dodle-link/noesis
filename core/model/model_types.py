# Copyright (c) Napol Thanarangkaun
# Licensed under the MIT License - See LICENSE file for details

from array import array
from typing import Any, NotRequired, TypedDict


class BioSignals(TypedDict):
    novelty: float
    stress: float
    recovery: float
    arousal: float


class ActionModel(TypedDict):
    count: int
    meanDelta: dict[str, float]


class SelfModel(TypedDict):
    actions: dict[str, ActionModel]
    predictionCount: int
    meanAbsoluteError: float
    lastPrediction: dict[str, Any] | None
    lastOutcome: dict[str, Any] | None
    lastError: float


class MemoryItem(TypedDict):
    id: str
    timestamp: int
    input: Any
    action: str | None
    result: Any
    reward: float | None
    importance: float
    previousState: NotRequired[dict[str, float]]
    prediction: NotRequired[dict[str, float] | None]
    outcome: NotRequired[dict[str, float] | None]


class Goal(TypedDict):
    id: str
    priority: float
    target: dict[str, float]


class Rule(TypedDict):
    id: str
    condition: dict[str, Any]
    action: dict[str, Any]
    priority: float
    enabled: bool
    success: int
    failure: int
    safety: NotRequired[bool]


class Workspace(TypedDict):
    version: int
    cycle: int
    focus: str
    externalInput: Any
    internalState: dict[str, Any]
    providerAnalysis: dict[str, Any] | None
    goal: str | None
    intention: str | None
    prediction: dict[str, float] | None
    outcome: dict[str, float] | None
    predictionError: float
    memories: list[dict[str, Any]]
    broadcast: dict[str, Any]
    presentSelf: NotRequired[dict[str, Any] | None]
    decisionSource: NotRequired[str]
    candidates: NotRequired[list[dict[str, Any]]]


class EngineState(TypedDict):
    energy: float
    curiosity: float
    confidence: float
    stability: float
    cycle: int
    lastAction: str | None
    lastReward: float
    bioSignals: BioSignals
    selfModel: SelfModel
    workspace: Workspace
    createdAt: int
    updatedAt: int


class NetworkParams(TypedDict):
    inputSize: int
    hiddenSize: int
    outputSize: int
    weights1: array
    bias1: array
    weights2: array
    bias2: array
    policyTrained: NotRequired[bool]
    trainingMethod: NotRequired[str]
    featureSchema: NotRequired[str]


class Model(TypedDict):
    version: int
    id: list[int]
    createdAt: int
    updatedAt: int
    randomSeed: int
    network: NetworkParams
    memory: list[MemoryItem]
    rules: list[Rule]
    behavior: list[list[Any]]
    state: EngineState
    goals: list[Goal]


class StepResult(TypedDict):
    """Snapshot returned by AIEngine.step(); `reply` is added by AIEngine.respond()."""

    perception: dict[str, Any]
    interpretation: dict[str, Any]
    action: dict[str, Any]
    prediction: dict[str, Any]
    workspace: Workspace
    result: dict[str, Any]
    evaluation: dict[str, Any]
    state: EngineState
    reply: NotRequired[str]
