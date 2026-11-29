#!/usr/bin/env python3
"""Reference gateway for noesis-biocompute/v1 backed by an in-silico gene-circuit simulation.

It only runs a numerical model (a repressilator); it does not control lab equipment or
organisms. Replace it with an approved platform adapter for real work.
"""

import math

from compute_gateway import Cancelled, ComputeGateway, GatewayError, is_int, serve_main  # noqa: F401

PROTOCOL = "noesis-biocompute/v1"
PLATFORM = "noesis-reference-biosim"
OPERATION = "simulate-gene-circuit"
MAX_STEPS = 20000
MAX_SAMPLES = 200
MAX_LEVEL = 1e6

# Pass as BiocomputationProvider(operation_schemas={"simulate-gene-circuit": SIMULATE_GENE_CIRCUIT_SCHEMA}).
SIMULATE_GENE_CIRCUIT_SCHEMA = {
    "type": "object",
    "properties": {
        "steps": {"type": "integer", "minimum": 1, "maximum": MAX_STEPS},
        "dt": {"type": "number", "minimum": 0.0001, "maximum": 0.1},
        "alpha": {"type": "number", "minimum": 0, "maximum": 1000},
        "beta": {"type": "number", "minimum": 0, "maximum": 100},
        "hill": {"type": "number", "minimum": 1, "maximum": 10},
        "initial": {
            "type": "array",
            "minItems": 3,
            "maxItems": 3,
            "items": {"type": "number", "minimum": 0, "maximum": 1000},
        },
    },
    "required": ["steps", "dt"],
    "additionalProperties": False,
}

_DEFAULTS = {"alpha": 216.0, "beta": 5.0, "hill": 2.0, "initial": [5.0, 0.0, 15.0]}


def _number(value, name, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise GatewayError(400, f"{name} must be a finite number.")
    if not low <= value <= high:
        raise GatewayError(400, f"{name} must be between {low} and {high}.")
    return float(value)


def validate_circuit(inputs):
    """Return (steps, dt, alpha, beta, hill, initial) or raise GatewayError(400)."""
    allowed = {"steps", "dt", "alpha", "beta", "hill", "initial"}
    if not isinstance(inputs, dict) or set(inputs) - allowed:
        raise GatewayError(400, "Inputs must be an object with steps, dt, and optional alpha, beta, hill, initial.")
    steps = inputs.get("steps")
    if not is_int(steps) or not 1 <= steps <= MAX_STEPS:
        raise GatewayError(400, f"steps must be an integer from 1 to {MAX_STEPS}.")
    if "dt" not in inputs:
        raise GatewayError(400, "dt is required.")
    dt = _number(inputs["dt"], "dt", 0.0001, 0.1)
    alpha = _number(inputs.get("alpha", _DEFAULTS["alpha"]), "alpha", 0, 1000)
    beta = _number(inputs.get("beta", _DEFAULTS["beta"]), "beta", 0, 100)
    hill = _number(inputs.get("hill", _DEFAULTS["hill"]), "hill", 1, 10)
    initial = inputs.get("initial", _DEFAULTS["initial"])
    if not isinstance(initial, list) or len(initial) != 3:
        raise GatewayError(400, "initial must be a list of three numbers.")
    initial = [_number(level, "initial level", 0, 1000) for level in initial]
    return steps, dt, alpha, beta, hill, initial


def simulate_repressilator(steps, dt, alpha, beta, hill, initial, cancelled=None):
    """Explicit-Euler integration; returns (times, protein_levels) sampled at most MAX_SAMPLES times."""
    mrna = [0.0, 0.0, 0.0]
    protein = list(initial)
    stride = max(1, steps // MAX_SAMPLES)
    times, samples = [0.0], [list(protein)]
    for step in range(1, steps + 1):
        if cancelled is not None and step % 256 == 0 and cancelled.is_set():
            raise Cancelled()
        next_mrna = [
            mrna[i] + dt * (-mrna[i] + alpha / (1 + protein[i - 1] ** hill)) for i in range(3)
        ]
        next_protein = [protein[i] + dt * (-beta * (protein[i] - mrna[i])) for i in range(3)]
        mrna, protein = next_mrna, next_protein
        if not all(0 <= level < MAX_LEVEL for level in protein):
            raise GatewayError(422, "Simulation became unstable; reduce dt or the rate parameters.")
        if step % stride == 0:
            times.append(round(step * dt, 10))
            samples.append(list(protein))
    return times, samples


class BiocomputeGateway(ComputeGateway):
    PROTOCOL = PROTOCOL
    PLATFORM = PLATFORM
    OPERATION = OPERATION
    ENV_PREFIX = "NOESIS_BIOCOMPUTE"

    def validate(self, inputs):
        return validate_circuit(inputs)

    def run(self, normalized, cancelled):
        steps, dt, alpha, beta, hill, initial = normalized
        times, proteins = simulate_repressilator(steps, dt, alpha, beta, hill, initial, cancelled)
        details = {
            "method": "repressilator-euler",
            "steps": steps,
            "dt": dt,
            "quality_control": "in-silico simulation; no wet-lab data",
        }
        return {"time": times, "proteins": proteins, "final": proteins[-1]}, details


def main():
    serve_main(BiocomputeGateway, "Run the reference noesis-biocompute/v1 gateway.", 8766)


if __name__ == "__main__":
    main()
