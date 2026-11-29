# Copyright (c) Napol Thanarangkaun
# Licensed under the MIT License - See LICENSE file for details

from .model_types import BioSignals, EngineState, Goal, Rule, SelfModel, Workspace
from .model_utils import now

PIXEL_INPUT_SIZE = 8
PIXEL_OUTPUT_SIZE = 2
ACTION_LABELS = ("rest", "explore", "learn", "observe")

# Input-vector layout for action-state-text-v1 and action-context-v2 networks.
FEATURE_TEXT_LENGTH = 4
FEATURE_IS_USER_INPUT = 5
FEATURE_MEMORY_FILL = 6
FEATURE_TEXT_HASH_START = 7
FEATURE_TEXT_HASH_END_CONTEXTUAL = 9
FEATURE_GOAL_GAP_START = 9
FEATURE_RECALLED_ACTION_START = 12

# Pixel network layout, mirrored by pixel_model.mjs.
PIXEL_FEATURES = (
    "x", "y", "velocityX", "velocityY", "pointerDx", "pointerDy", "hasPointer", "excitement",
)

# Per-action deltas to state and bio signals, plus a reward bonus; other actions use DEFAULT_ACTION_EFFECT.
ACTION_EFFECTS = {
    "rest": {
        "state": {"energy": 10, "curiosity": -2},
        "bio": {"stress": -0.15, "recovery": 0.2, "novelty": -0.1},
        "reward": 0,
    },
    "explore": {
        "state": {"energy": -8, "curiosity": -10},
        "bio": {"stress": 0.1, "recovery": -0.1, "novelty": 0.15},
        "reward": 0.5,
    },
    "learn": {
        "state": {"energy": -3, "confidence": 5},
        "bio": {"stress": 0.03, "recovery": -0.05, "novelty": -0.05},
        "reward": 0,
    },
}
DEFAULT_ACTION_EFFECT = {
    "state": {"energy": -1},
    "bio": {"stress": 0, "recovery": 0, "novelty": -0.02},
    "reward": 0,
}


def create_initial_self_model() -> SelfModel:
    return {
        "actions": {},
        "predictionCount": 0,
        "meanAbsoluteError": 0.0,
        "lastPrediction": None,
        "lastOutcome": None,
        "lastError": 0.0,
    }


def create_initial_bio_signals() -> BioSignals:
    return {"novelty": 0.0, "stress": 0.1, "recovery": 0.5, "arousal": 0.05}


def create_initial_workspace() -> Workspace:
    return {
        "version": 2,
        "cycle": 0,
        "focus": "idle",
        "externalInput": None,
        "internalState": {},
        "presentSelf": None,
        "providerAnalysis": None,
        "goal": None,
        "intention": None,
        "prediction": None,
        "outcome": None,
        "predictionError": 0.0,
        "memories": [],
        "broadcast": {},
    }


def create_initial_state() -> EngineState:
    timestamp = now()
    return {
        "energy": 72,
        "curiosity": 50,
        "confidence": 50,
        "stability": 80,
        "cycle": 0,
        "lastAction": None,
        "lastReward": 0,
        "bioSignals": create_initial_bio_signals(),
        "selfModel": create_initial_self_model(),
        "workspace": create_initial_workspace(),
        "createdAt": timestamp,
        "updatedAt": timestamp,
    }


def create_initial_goals() -> list[Goal]:
    return [
        {"id": "survive", "priority": 100, "target": {"energyMin": 20}},
        {"id": "explore", "priority": 50, "target": {"curiosityMin": 60}},
        {"id": "learn", "priority": 40, "target": {"confidenceMin": 50}},
    ]


def create_initial_rules() -> list[Rule]:
    return [
        {
            "id": "rest-low-energy",
            "condition": {"type": "less-than", "variable": "energy", "value": 20},
            "action": {"type": "rest"},
            "priority": 100,
            "enabled": True,
            "safety": True,
            "success": 0,
            "failure": 0,
        },
        {
            "id": "explore-high-curiosity",
            "condition": {"type": "greater-than", "variable": "curiosity", "value": 70},
            "action": {"type": "explore"},
            "priority": 60,
            "enabled": True,
            "success": 0,
            "failure": 0,
        },
        {
            "id": "observe-default",
            "condition": {"type": "always"},
            "action": {"type": "observe"},
            "priority": 10,
            "enabled": True,
            "success": 0,
            "failure": 0,
        },
    ]


def create_initial_behavior():
    return [
        ["READ", "energy"],
        ["LESS_THAN", 20],
        ["IF"],
        ["ACTION", "rest"],
        ["ELSE"],
        ["READ", "curiosity"],
        ["GREATER_THAN", 70],
        ["IF"],
        ["ACTION", "explore"],
        ["ELSE"],
        ["ACTION", "observe"],
        ["END"],
        ["END"],
    ]
