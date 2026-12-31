# Copyright (c) Napol Thanarangkaun
# Licensed under the MIT License - See LICENSE file for details

import contextlib
import os
import secrets
import stat
from array import array
from typing import cast

from .model_config import CONFIG, MAGIC
from .model_formats import deserialize_model, serialize_gguf_model, serialize_model, validate_model
from .model_network import TinyNetwork
from .model_state import (
    ACTION_LABELS,
    create_initial_behavior,
    create_initial_goals,
    create_initial_rules,
    create_initial_state,
)
from .model_types import Model, NetworkParams
from .model_utils import Random, now, random_int


def create_model(seed=None) -> Model:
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


def _load_onnx_network(path) -> NetworkParams:
    try:
        import onnx  # pyright: ignore[reportMissingImports]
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
        elif hasattr(bias, "tolist"):
            bias = bias.tolist()
        else:
            bias = list(bias)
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
    return {
        "inputSize": len(weights1[0]),
        "hiddenSize": len(weights1),
        "outputSize": len(weights2),
        "weights1": array("f", (value for row in weights1 for value in row)),
        "bias1": array("f", bias1),
        "weights2": array("f", (value for row in weights2 for value in row)),
        "bias2": array("f", bias2),
    }


def load_model_file(path: str | os.PathLike[str]) -> Model:
    path = os.fspath(path)
    with open(path, "rb") as model_file:
        data = model_file.read()
    if data.startswith(MAGIC):
        return cast(Model, deserialize_model(data))
    if os.path.splitext(path)[1].lower() != ".onnx":
        raise ValueError("Unsupported model file format.")
    network = _load_onnx_network(path)
    # ONNX carries no training metadata, so only an action-policy shape is trusted as one.
    is_policy = network["inputSize"] == CONFIG["INPUT_SIZE"] and network["outputSize"] == len(ACTION_LABELS)
    network["policyTrained"] = is_policy
    network["trainingMethod"] = "onnx-import"
    network["featureSchema"] = "action-state-text-v1" if is_policy else "unspecified"
    model = create_model()
    model["network"] = network
    validate_model(model)
    return model


def _write_model_artifacts(artifacts):
    staged = []
    try:
        for path, data in artifacts:
            path = os.fsdecode(os.fspath(path))
            directory = os.path.dirname(os.path.abspath(path))
            temporary_path = os.path.join(directory, f".{os.path.basename(path)}.{secrets.token_hex(8)}.tmp")
            # Unlike tempfile (always 0600), open() honors the umask.
            with open(temporary_path, "xb") as temporary_file:
                staged.append((temporary_path, path))
                with contextlib.suppress(FileNotFoundError):
                    os.chmod(temporary_path, stat.S_IMODE(os.stat(path).st_mode))
                temporary_file.write(data)
        for temporary_path, path in staged:
            os.replace(temporary_path, path)
    finally:
        for temporary_path, _ in staged:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary_path)


def create_model_file(path, seed=None):
    model = create_model(seed)
    _write_model_artifacts(((path, serialize_model(model)),))
    return model


def create_gguf_model_file(path, model):
    _write_model_artifacts(((path, serialize_gguf_model(model)),))
