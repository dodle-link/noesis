#!/usr/bin/env python3
"""Reference gateway for noesis-quantum/v1 backed by a local statevector simulator.

It demonstrates the contract that core/model's QuantumProvider expects. Replace the
simulator with a real SDK or cloud backend for production use.
"""

import bisect
import cmath
import math
import os
import random

from compute_gateway import (  # noqa: F401
    MAX_BODY_SIZE,
    Cancelled,
    ComputeGateway,
    GatewayError,
    create_server,
    is_int,
    serve_main,
)

PROTOCOL = "noesis-quantum/v1"
PLATFORM = "noesis-reference-simulator"
OPERATION = "sample-circuit"
MAX_QUBITS = 12
MAX_GATES = 500
MAX_SHOTS = 4096
BACKENDS = ("reference", "qiskit-aer")

ONE_QUBIT_GATES = frozenset(("h", "x", "y", "z", "s", "t"))
ROTATION_GATES = frozenset(("rx", "ry", "rz"))
TWO_QUBIT_GATES = frozenset(("cx", "cz", "swap"))
ALL_GATES = sorted(ONE_QUBIT_GATES | ROTATION_GATES | TWO_QUBIT_GATES)

# Pass as QuantumProvider(operation_schemas={"sample-circuit": SAMPLE_CIRCUIT_SCHEMA}).
SAMPLE_CIRCUIT_SCHEMA = {
    "type": "object",
    "properties": {
        "qubits": {"type": "integer", "minimum": 1, "maximum": MAX_QUBITS},
        "gates": {
            "type": "array",
            "maxItems": MAX_GATES,
            "items": {
                "type": "object",
                "properties": {
                    "gate": {"type": "string", "enum": ALL_GATES},
                    "qubits": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 2,
                        "items": {"type": "integer", "minimum": 0, "maximum": MAX_QUBITS - 1},
                    },
                    "angle": {"type": "number"},
                },
                "required": ["gate", "qubits"],
                "additionalProperties": False,
            },
        },
        "shots": {"type": "integer", "minimum": 1, "maximum": MAX_SHOTS},
        "seed": {"type": "integer"},
    },
    "required": ["qubits", "gates", "shots"],
    "additionalProperties": False,
}


def _matrix(name, angle):
    root = 1 / math.sqrt(2)
    if name == "h":
        return root, root, root, -root
    if name == "x":
        return 0, 1, 1, 0
    if name == "y":
        return 0, -1j, 1j, 0
    if name == "z":
        return 1, 0, 0, -1
    if name == "s":
        return 1, 0, 0, 1j
    if name == "t":
        return 1, 0, 0, cmath.exp(1j * math.pi / 4)
    cosine, sine = math.cos(angle / 2), math.sin(angle / 2)
    if name == "rx":
        return cosine, -1j * sine, -1j * sine, cosine
    if name == "ry":
        return cosine, -sine, sine, cosine
    return cmath.exp(-1j * angle / 2), 0, 0, cmath.exp(1j * angle / 2)


def validate_circuit(inputs):
    """Return (qubits, gates, shots, seed) or raise GatewayError(400)."""
    if not isinstance(inputs, dict) or set(inputs) - {"qubits", "gates", "shots", "seed"}:
        raise GatewayError(400, "Circuit inputs must be an object with qubits, gates, shots, and optional seed.")
    qubits, gates, shots, seed = inputs.get("qubits"), inputs.get("gates"), inputs.get("shots"), inputs.get("seed")
    if not is_int(qubits) or not 1 <= qubits <= MAX_QUBITS:
        raise GatewayError(400, f"qubits must be an integer from 1 to {MAX_QUBITS}.")
    if not is_int(shots) or not 1 <= shots <= MAX_SHOTS:
        raise GatewayError(400, f"shots must be an integer from 1 to {MAX_SHOTS}.")
    if seed is not None and not is_int(seed):
        raise GatewayError(400, "seed must be an integer.")
    if not isinstance(gates, list) or len(gates) > MAX_GATES:
        raise GatewayError(400, f"gates must be a list of at most {MAX_GATES} items.")
    normalized = []
    for gate in gates:
        if not isinstance(gate, dict) or set(gate) - {"gate", "qubits", "angle"}:
            raise GatewayError(400, "Each gate must be an object with gate, qubits, and optional angle.")
        name, targets, angle = gate.get("gate"), gate.get("qubits"), gate.get("angle")
        if name not in ALL_GATES:
            raise GatewayError(400, "Unsupported gate.")
        expected = 2 if name in TWO_QUBIT_GATES else 1
        if (
            not isinstance(targets, list)
            or len(targets) != expected
            or any(not is_int(target) or not 0 <= target < qubits for target in targets)
            or len(set(targets)) != expected
        ):
            raise GatewayError(400, f"Gate '{name}' needs {expected} distinct qubit index(es) below {qubits}.")
        if name in ROTATION_GATES:
            if isinstance(angle, bool) or not isinstance(angle, (int, float)) or not math.isfinite(angle):
                raise GatewayError(400, f"Gate '{name}' needs a finite numeric angle.")
        elif angle is not None:
            raise GatewayError(400, f"Gate '{name}' does not take an angle.")
        normalized.append((name, tuple(targets), float(angle) if angle is not None else 0.0))
    return qubits, normalized, shots, seed


def simulate(qubits, gates, cancelled=None):
    """Return the final statevector; qubit 0 is the least significant bit."""
    size = 1 << qubits
    state = [0j] * size
    state[0] = 1 + 0j
    for name, targets, angle in gates:
        if cancelled is not None and cancelled.is_set():
            raise Cancelled()
        if name in TWO_QUBIT_GATES:
            first, second = targets
            if name == "cx":
                control, target = 1 << first, 1 << second
                for index in range(size):
                    if index & control and not index & target:
                        partner = index | target
                        state[index], state[partner] = state[partner], state[index]
            elif name == "cz":
                mask = (1 << first) | (1 << second)
                for index in range(size):
                    if index & mask == mask:
                        state[index] = -state[index]
            else:
                low, high = 1 << first, 1 << second
                for index in range(size):
                    if index & low and not index & high:
                        partner = index ^ low ^ high
                        state[index], state[partner] = state[partner], state[index]
            continue
        m00, m01, m10, m11 = _matrix(name, angle)
        bit = 1 << targets[0]
        for index in range(size):
            if not index & bit:
                partner = index | bit
                low, high = state[index], state[partner]
                state[index] = m00 * low + m01 * high
                state[partner] = m10 * low + m11 * high
    return state


def sample_counts(state, qubits, shots, seed=None):
    cumulative, total = [], 0.0
    for amplitude in state:
        total += abs(amplitude) ** 2
        cumulative.append(total)
    rng = random.Random(seed)
    counts = {}
    for _ in range(shots):
        index = min(bisect.bisect_left(cumulative, rng.random() * total), len(state) - 1)
        key = format(index, f"0{qubits}b")
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))


def _load_qiskit():
    try:
        from qiskit import QuantumCircuit
        from qiskit_aer import AerSimulator
    except ImportError as error:
        raise ValueError("Install qiskit and qiskit-aer to use the 'qiskit-aer' backend.") from error
    return QuantumCircuit, AerSimulator()


class QuantumGateway(ComputeGateway):
    PROTOCOL = PROTOCOL
    PLATFORM = PLATFORM
    OPERATION = OPERATION
    ENV_PREFIX = "NOESIS_QUANTUM"

    def __init__(self, approval_validator, api_key=None, max_workers=2, backend=None):
        super().__init__(approval_validator, api_key, max_workers)
        self.backend = backend or os.environ.get("NOESIS_QUANTUM_BACKEND", "reference")
        if self.backend not in BACKENDS:
            raise ValueError(f"Quantum backend must be one of {BACKENDS}.")
        self._qiskit = _load_qiskit() if self.backend == "qiskit-aer" else None

    def validate(self, inputs):
        return validate_circuit(inputs)

    def _run_qiskit(self, qubits, gates, shots, seed, cancelled):
        circuit_class, simulator = self._qiskit
        circuit = circuit_class(qubits)
        for name, targets, angle in gates:
            if cancelled is not None and cancelled.is_set():
                raise Cancelled()
            if name in ROTATION_GATES:
                getattr(circuit, name)(angle, *targets)
            else:
                getattr(circuit, name)(*targets)
        circuit.measure_all()
        options = {"shots": shots}
        if seed is not None:
            options["seed_simulator"] = seed % (2**31)
        return dict(sorted(simulator.run(circuit, **options).result().get_counts().items()))

    def run(self, normalized, cancelled):
        qubits, gates, shots, seed = normalized
        if self._qiskit is not None:
            counts = self._run_qiskit(qubits, gates, shots, seed, cancelled)
            method, quality = "qiskit-aer", "noiseless Aer simulation"
        else:
            counts = sample_counts(simulate(qubits, gates, cancelled), qubits, shots, seed)
            method, quality = "statevector", "noiseless simulation"
        details = {"method": method, "qubits": qubits, "gates": len(gates), "quality_control": quality}
        return {"counts": counts, "shots": shots, "qubits": qubits}, details


def main():
    serve_main(QuantumGateway, "Run the reference noesis-quantum/v1 gateway.", 8765)


if __name__ == "__main__":
    main()
