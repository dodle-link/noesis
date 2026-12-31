---
license: mit
tags:
    - noesis
    - stateful-agent
    - custom-model-format
---
# Noesis Core Model

A small, dependency-light Python agent that selects actions using rules, goals, and memory. The action policy can be trained, and a language model can be plugged in for replies. The browser pixel demo uses its own separate model.

> **Scope:** Actions are simulation steps only. They never perform anything outside the Python process.

## Contents

- [Quick start](#quick-start)
- [How it works](#how-it-works)
- [External compute](#external-compute)
- [Training](#training)
- [Browser pixel demo](#browser-pixel-demo)
- [Project layout](#project-layout)
- [Documentation](#documentation)
- [Development](#development)
- [License](#license)

## Quick start

**Requirements:** Python 3.11+. NumPy is optional and only speeds up larger networks. Run all commands from `core/model` so imports and file paths resolve.

The repository ships with a ready-to-use model, `noe-model.dodl`:

```python
from me import AIEngine, load_model_file

engine = AIEngine(load_model_file("noe-model.dodl"))
result = engine.step({"type": "user_input", "value": "hello"})
print(result["action"])
```

`step()` updates the engine's in-memory state and returns a snapshot containing the chosen action, the new state, and related data.

### Saving state

```python
with open("my-model.dodl", "wb") as model_file:
    model_file.write(engine.export_model())
```

Load `my-model.dodl` later to resume. Using a new filename leaves the bundled model untouched.

### Generating a default model

```bash
python3 me.py
```

> **Warning:** This overwrites `noe-model.dodl` and `noe-model.F32.gguf` in the current directory. Pass `--output my-model.dodl` to keep the bundled files.

## How it works

Each `step()` call:

1. Reads the input and the current state.
2. Chooses an action. Rules and eligible goals can override the trained policy; without a policy, the agent relies on rules and behavior alone.
3. Updates state, memory, rules, and the record of action outcomes. Network weights are **not** trained during a step.

Behavior notes:

- The workspace snapshot records what the agent decided, predicted, and observed.
- Memory recall matches overlapping words, not meaning.
- When a goal is unmet, past action effects can influence the next choice. Explicit non-`observe` rules still take precedence.
- Uncertainty values are rough estimates, not calibrated probabilities.
- Provider analysis never selects actions.

### Present Self

Every snapshot includes `workspace.presentSelf`, inspired by Present Self Theory:

| Field | Meaning |
| --- | --- |
| `here` | The input (not a physical location) |
| `now` | The timestamp and step cycle |
| `self` | Pre-action state, previous action, and simulated bio signals |

It is saved with the model and broadcast with the workspace, but it has no influence on action selection.

### Limitations

All of the above is software bookkeeping. It is not a biological measurement, a quantum simulation, or evidence of consciousness. Biocomputation and quantum results come only from an external gateway that you connect.

## External compute

The model can send explicit tasks to a separately deployed biocomputation or quantum-computing gateway. It runs neither itself, and model actions never trigger these calls.

```python
from me import AIEngine, QuantumProvider

provider = QuantumProvider(
    "http://127.0.0.1:8765/compute",
    jobs_endpoint="http://127.0.0.1:8765/jobs",
    operation_schemas={"sample-circuit": {"type": "object"}},
)
engine = AIEngine()
result = engine.compute_quantum(
    {"operation": "sample-circuit", "inputs": {"qubits": 1, "gates": [{"gate": "h", "qubits": [0]}], "shots": 100}},
    provider,
    approval_id="approval-issued-by-your-review-system",
)
```

`BiocomputationProvider` and `QuantumProvider` share one client with these requirements:

- HTTPS (or localhost) transport and a bearer key.
- An allowlist of operations with input schemas.
- A human approval ID for every run.
- An async job lifecycle: `submit_task`, `get_job`, `cancel_job`.

`compute_biological()` and `compute_quantum()` do not change model state.

### Review queue

To queue a task for review, call `propose_compute()`, then either `run_proposal()` (with an approval ID) or `discard_proposal()`. Proposals live in memory only and are not saved with the model.

### Reference gateways

Development gateways are in `gateway/src/compute/`: a statevector quantum simulator (optional Qiskit Aer backend) and an in-silico gene-circuit simulation.

```bash
python3 gateway/run.py quantum_gateway
python3 gateway/run.py bio_gateway
```

See [Providers](https://github.com/dodle-link/noesis/blob/main/core/docs/model-providers.md) for setup.

## Training

Train the action policy:

```bash
python3 me.py --train-actions --seed 123
```

This overwrites `noe-action-model.dodl` and its GGUF file in the current directory.

Training labels come from the same thresholds the rules use, so the resulting policy imitates the rules. To learn from rewards instead, see [recorded outcomes](https://github.com/dodle-link/noesis/blob/main/core/docs/model-training.md#train-from-recorded-outcomes).

For options, demonstrations, and safety rules, see the [training guide](https://github.com/dodle-link/noesis/blob/main/core/docs/model-training.md) and the [evaluation guide](https://github.com/dodle-link/noesis/blob/main/core/docs/model-evaluation.md).

## Browser pixel demo

A separate network steers a pixel in the browser. Serve `core/model` over HTTP:

```bash
python3 -m http.server 8000
```

Then open `http://localhost:8000/`, or try the [live demo](https://noesis.dodle.link/model/). The demo loads `noe-pixel-model.dodl` and falls back to built-in steering if the file is missing or invalid.

To train a new pixel model:

```bash
python3 me.py --train-pixel
```

This overwrites `noe-pixel-model.dodl` and `noe-pixel-model.F32.gguf`; `noe-model.dodl` is left alone. The browser only runs the saved model and never trains it. See the [training guide](https://github.com/dodle-link/noesis/blob/main/core/docs/model-training.md#pixel-model) for options.

## Project layout

| File | Purpose |
| --- | --- |
| `me.py` | CLI entry point; re-exports the public import surface |
| `model_engine.py` | The `AIEngine` agent |
| `model_training.py` | Training |
| `model_evaluation.py` | Model, scenario, and outcome evaluation |
| `model_action.py` | Action-policy examples and metrics |
| `model_pixel.py` | Pixel examples and metrics |
| `model_state.py` | Initial state, goals, rules, and per-action effects (`ACTION_EFFECTS`) |
| `model_io.py` | Model creation, DODL and ONNX loading, atomic writes |
| `model_merge.py` | `merge_models` |
| `model_network.py` | Neural network (SGD, mini-batch, Adam) |
| `model_memory.py` | Memory store |
| `model_rules.py` | Rule and behavior engines |
| `model_utils.py` | Helpers |
| `model_types.py` | `TypedDict` definitions for the model, state, workspace, memory items, and `step()` result |
| `model_config.py`, `model_formats.py` | Model limits and file handling |
| `model_providers.py` | Language-model, biocomputation, and quantum-computing clients |
| `index.html`, `me.js`, `pixel_model.mjs` | Browser demo |
| `noe-model*`, `noe-pixel-model*` | Bundled agent and pixel models |

## Documentation

- [Model files and API](https://github.com/dodle-link/noesis/blob/main/core/docs/model-formats.md): DODL, GGUF, serialization, merging.
- [Providers](https://github.com/dodle-link/noesis/blob/main/core/docs/model-providers.md): language-model replies and the biocomputation and quantum gateways.
- [Training](https://github.com/dodle-link/noesis/blob/main/core/docs/model-training.md) and [evaluation](https://github.com/dodle-link/noesis/blob/main/core/docs/model-evaluation.md).

## Development

If you change behavior, update the docs and run from `core`:

```bash
python3 -m unittest discover -s tests -p 'test_model*.py'
```

If you change the reference gateways, also run from `gateway`:

```bash
python3 -m unittest discover -s tests
```

CI also runs `ruff check` and `pyright` using `core/pyproject.toml`.

`model` is a package with relative imports, so from `core` use `python3 -m model.me --help`. Running `python3 me.py` from `core/model` still works because `me.py` re-enters through the package.

## License

MIT, see [LICENSE](https://github.com/dodle-link/noesis/blob/main/core/model/LICENSE). Some components carry their own license files.
