# Copyright (c) Napol Thanarangkaun
# Licensed under the MIT License - See LICENSE file for details

from typing import Any, TypedDict


class BioSignals(TypedDict):
    novelty: float
    stress: float
    recovery: float
    arousal: float


class Workspace(TypedDict, total=False):
    version: int
    cycle: int
    focus: str
    externalInput: Any
    internalState: dict[str, Any]
    presentSelf: dict[str, Any] | None
    providerAnalysis: dict[str, Any] | None
    goal: dict[str, Any] | None
    intention: str | None
    prediction: dict[str, Any] | None
    outcome: dict[str, Any] | None
    predictionError: float
    memories: list[dict[str, Any]]
    broadcast: dict[str, Any]
    decisionSource: str
    candidates: list[dict[str, Any]]


class EngineState(TypedDict):
    energy: float
    curiosity: float
    confidence: float
    stability: float
    cycle: int
    lastAction: str | None
    lastReward: float
    bioSignals: BioSignals
    selfModel: dict[str, Any]
    workspace: Workspace
    createdAt: Any
    updatedAt: Any


class StepResult(TypedDict, total=False):
    """Snapshot returned by AIEngine.step(); `reply` is added by AIEngine.respond()."""

    perception: dict[str, Any]
    interpretation: dict[str, Any]
    action: dict[str, Any]
    prediction: dict[str, Any]
    workspace: Workspace
    result: dict[str, Any]
    evaluation: dict[str, Any]
    state: EngineState
    reply: str
