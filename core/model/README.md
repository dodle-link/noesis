---
license: mit
tags:
    - noesis
    - stateful-agent
    - custom-model-format
---
# Core Model

A small Python agent that picks actions from rules, goals, and memory. You can train its action policy, or plug in a language model for replies. The browser pixel demo has its own separate model.

Its actions are simulation steps only. They never perform anything outside the process.

## Quick start

You need Python 3.11+. NumPy is optional and only helps with larger networks. Run everything from `core/model` so imports and file paths work.

The repo ships with `noe-model.dodl`, so you can load it right away:

```python
from me import AIEngine, load_model_file

engine = AIEngine(load_model_file("noe-model.dodl"))
result = engine.step({"type": "user_input", "value": "hello"})
print(result["action"])
```

`step()` changes the engine's state in memory and returns a snapshot with the chosen action, the state, and more. To keep that state, save it:

```python
with open("my-model.dodl", "wb") as model_file:
    model_file.write(engine.export_model())
```

Load `my-model.dodl` next time to pick up where you left off. Using a new filename leaves the original untouched.

For a fresh default model:

```bash
python3 me.py
```

This overwrites `noe-model.dodl` and `noe-model.F32.gguf` in the current directory. Run it somewhere else if you want to keep the bundled files.

## How it works

Each `step()` call does three things:

1. Reads the input and the current state.
2. Picks an action. Rules and eligible goals can override the trained policy, and with no policy it relies on rules and behavior alone.
3. Updates state, memory, rules, and the record of action outcomes. Network weights are not trained here.

A few details worth knowing:

- The workspace snapshot records what the agent decided, predicted, and observed.
- Memory recall matches overlapping words, not meaning.
- When a goal is unmet, past action effects can nudge the next choice. Explicit non-`observe` rules still win.
- Uncertainty values are rough estimates, not calibrated probabilities. Provider analysis never picks actions.

Every snapshot also carries `workspace.presentSelf`, inspired by Present Self Theory: `here` is the input (not a physical place), `now` is the timestamp and step cycle, and `self` is the pre-action state, previous action, and simulated bio signals. It's saved with the model and broadcast with the workspace, but has no say in which action is chosen.

All of this is software bookkeeping. It isn't a biological measurement, a quantum simulation, or evidence of consciousness. Biocomputation and quantum results come only from an external gateway you connect, as described below.

## External compute

The model can send explicit tasks to a separately deployed biocomputation or quantum-computing gateway. It does not run either itself, and model actions never trigger these calls.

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

- `BiocomputationProvider` and `QuantumProvider` share one client: HTTPS (or localhost), a bearer key, an allowlist of operations with input schemas, a required human approval ID, and an async job lifecycle (`submit_task`, `get_job`, `cancel_job`). `compute_biological()` and `compute_quantum()` don't change model state.
- To queue a task for review instead, use `propose_compute()`, then `run_proposal()` with an approval ID or `discard_proposal()`. Proposals are in memory only and are not saved with the model.
- Reference gateways for development are in `gateway/src/compute/`: a statevector quantum simulator (optional Qiskit Aer backend) and an in-silico gene-circuit simulation. Start them with `python3 gateway/run.py quantum_gateway` or `bio_gateway`. See [Providers](https://github.com/dodle-link/noesis/blob/main/core/docs/model-providers.md) for setup.

## Training

Train the action policy with:

```bash
python3 me.py --train-actions --seed 123
```

This overwrites `noe-action-model.dodl` and its GGUF file in the current directory. The training labels come from the same thresholds the rules use, so the policy ends up imitating the rules. To learn from rewards instead, see [recorded outcomes](https://github.com/dodle-link/noesis/blob/main/core/docs/model-training.md#train-from-recorded-outcomes).

More in the [training guide](https://github.com/dodle-link/noesis/blob/main/core/docs/model-training.md) (options, demonstrations, safety rules) and the [evaluation guide](https://github.com/dodle-link/noesis/blob/main/core/docs/model-evaluation.md).

The browser demo uses a separate network to steer a pixel. Serve `core/model` over HTTP to try it:

```bash
python3 -m http.server 8000
```

Then open `http://localhost:8000/`, or use the [live demo](https://noesis.dodle.link/model/). It loads `noe-pixel-model.dodl` and falls back to built-in steering if the file is missing or invalid.

To train a new pixel model:

```bash
python3 me.py --train-pixel
```

This overwrites `noe-pixel-model.dodl` and `noe-pixel-model.F32.gguf` and leaves `noe-model.dodl` alone. The browser only runs the saved model; it never trains it. See the [training guide](https://github.com/dodle-link/noesis/blob/main/core/docs/model-training.md#pixel-model) for options.

## Files

- `me.py`: CLI entry point. Also re-exports everything below as the public import surface.
- `model_engine.py`, `model_training.py`, `model_state.py`: the `AIEngine` agent, training and evaluation, and the initial state, goals, rules, and per-action effects (`ACTION_EFFECTS`).
- `model_io.py`, `model_merge.py`: model creation, DODL and ONNX loading, atomic writes, and `merge_models`.
- `model_network.py`, `model_memory.py`, `model_rules.py`, `model_utils.py`: the network (SGD, mini-batch, Adam), memory store, rule and behavior engines, and helpers.
- `model_types.py`: `TypedDict` definitions for the model, state, workspace, memory items, and `step()` result.
- `model_config.py`, `model_formats.py`: model limits and file handling.
- `model_providers.py`: language-model, biocomputation, and quantum-computing clients.
- `index.html`, `me.js`, `pixel_model.mjs`: the browser demo.
- `noe-model*` and `noe-pixel-model*`: the bundled agent and pixel models.

## Reference

- [Model files and API](https://github.com/dodle-link/noesis/blob/main/core/docs/model-formats.md): DODL, GGUF, serialization, merging.
- [Providers](https://github.com/dodle-link/noesis/blob/main/core/docs/model-providers.md): language-model replies and the biocomputation and quantum gateways.
- [Training](https://github.com/dodle-link/noesis/blob/main/core/docs/model-training.md) and [evaluation](https://github.com/dodle-link/noesis/blob/main/core/docs/model-evaluation.md).

## License and contributing

MIT licensed, see [LICENSE](LICENSE). Some components carry their own license files.

If you change behavior, update the docs and run this from `core`:

```bash
python3 -m unittest discover -s tests -p 'test_model*.py'
```

If you change the reference gateways, also run `python3 -m unittest discover -s tests` from `gateway`.

CI also runs `ruff check` and `pyright` using `core/pyproject.toml`. `model` is a package with relative imports, so from `core` use `python3 -m model.me --help`. `python3 me.py` from `core/model` still works because `me.py` re-enters through the package.
