import json
import math
import os
import struct
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from model_test_support import ModelTestCase


class FormatTests(ModelTestCase):
    def test_storage_helpers_round_trip_and_reject_invalid_base64(self):
        encoded = self.model_module.encode_model_for_storage(b"model data")
        self.assertEqual(self.model_module.decode_model_from_storage(encoded), b"model data")
        with self.assertRaises(ValueError):
            self.model_module.decode_model_from_storage("not base64!")

    def test_gguf_tensor_layout_reproduces_network_output(self):
        model = self.model_module.create_model()
        data = self.model_module.serialize_gguf_model(model)
        _, tensor_count, metadata_count = struct.unpack_from("<IQQ", data, 4)
        offset = 24
        for _ in range(metadata_count):
            length = struct.unpack_from("<Q", data, offset)[0]
            offset += 8 + length
            value_type = struct.unpack_from("<I", data, offset)[0]
            offset += 4
            if value_type == 8:
                length = struct.unpack_from("<Q", data, offset)[0]
                offset += 8 + length
            else:
                self.assertEqual(value_type, 4)
                offset += 4
        descriptors = {}
        for _ in range(tensor_count):
            length = struct.unpack_from("<Q", data, offset)[0]
            offset += 8
            name = data[offset:offset + length].decode("utf-8")
            offset += length
            rank = struct.unpack_from("<I", data, offset)[0]
            offset += 4
            dimensions = struct.unpack_from(f"<{rank}Q", data, offset)
            offset += rank * 8
            tensor_type, tensor_offset = struct.unpack_from("<IQ", data, offset)
            offset += 12
            self.assertEqual(tensor_type, 0)
            descriptors[name] = (dimensions, tensor_offset)
        data_start = offset + (-offset % 32)
        restored = self.model_module.copy.deepcopy(model)
        for key in ("weights1", "bias1", "weights2", "bias2"):
            dimensions, tensor_offset = descriptors[f"network.{key}"]
            count = math.prod(dimensions)
            values = struct.unpack_from(f"<{count}f", data, data_start + tensor_offset)
            restored["network"][key] = self.model_module.array("f", values)
        inputs = self.model_module.array("f", [0.25] * model["network"]["inputSize"])
        original_output = self.model_module._network_from_model(model).forward(inputs)["output"]
        restored_output = self.model_module._network_from_model(restored).forward(inputs)["output"]
        self.assertEqual(original_output, restored_output)

    def test_checked_in_models_load_and_run(self):
        model_directory = os.path.dirname(self.model_module.__file__)
        for name in ("noe-model", "noe-action-model", "noe-pixel-model"):
            model = self.model_module.load_model_file(os.path.join(model_directory, f"{name}.dodl"))
            self.model_module.validate_model(model)
            network = self.model_module._network_from_model(model)
            output = network.forward(self.model_module.array("f", [0.5] * network.input_size))["output"]
            self.assertTrue(all(math.isfinite(value) for value in output), name)
            with open(os.path.join(model_directory, f"{name}.F32.gguf"), "rb") as gguf_file:
                self.assertEqual(gguf_file.read(4), b"GGUF", name)

    def test_models_with_unknown_versions_are_rejected(self):
        data = bytearray(self.model_module.serialize_model(self.model_module.create_model()))
        struct.pack_into("<H", data, 4, self.model_module.CONFIG["VERSION"] + 1)
        with self.assertRaisesRegex(ValueError, "version"):
            self.model_module.deserialize_model(bytes(data))

    def test_create_model_with_seed_is_reproducible(self):
        first = self.model_module.create_model(seed=11)
        second = self.model_module.create_model(seed=11)
        self.assertEqual(first["randomSeed"], second["randomSeed"])
        for key in ("weights1", "bias1", "weights2", "bias2"):
            self.assertEqual(list(first["network"][key]), list(second["network"][key]))
        self.assertNotEqual(first["id"], second["id"])

    def test_load_model_file_rejects_corrupt_files(self):
        valid = self.model_module.serialize_model(self.model_module.create_model(seed=1))
        with tempfile.TemporaryDirectory(prefix="corrupt-model-tests-") as directory:
            for name, data in (
                ("empty.dodl", b""),
                ("garbage.dodl", b"not a model at all"),
                ("truncated.dodl", valid[: len(valid) // 2]),
                ("trailing.dodl", valid + b"extra"),
                ("header-only.dodl", valid[:16]),
            ):
                path = os.path.join(directory, name)
                with open(path, "wb") as model_file:
                    model_file.write(data)
                with self.subTest(name=name), self.assertRaises(ValueError):
                    self.model_module.load_model_file(path)

    def test_merge_rejects_different_trained_feature_schemas(self):
        first = self.model_module.create_model()
        second = self.model_module.create_model()
        first["network"]["policyTrained"] = True
        second["network"]["policyTrained"] = True
        second["network"]["featureSchema"] = "action-context-v2"
        with self.assertRaisesRegex(ValueError, "matching feature schemas"):
            self.model_module.merge_models(first, second)

    def test_serialize_model_rejects_invalid_network_array_lengths(self):
        model = self.model_module.create_model()
        model["network"]["weights1"].pop()

        with self.assertRaisesRegex(ValueError, "weights1 array length"):
            self.model_module.serialize_model(model)

    def test_validate_model_rejects_malformed_runtime_metadata(self):
        invalid_models = []

        invalid_state = self.model_module.create_model()
        invalid_state["state"]["energy"] = "high"
        invalid_models.append((invalid_state, "state field 'energy'"))

        invalid_rule = self.model_module.create_model()
        invalid_rule["rules"][0]["enabled"] = 1
        invalid_models.append((invalid_rule, "invalid rule"))

        invalid_behavior = self.model_module.create_model()
        invalid_behavior["behavior"][0] = [[]]
        invalid_models.append((invalid_behavior, "invalid instruction"))

        invalid_goal = self.model_module.create_model()
        invalid_goal["goals"][0]["target"]["energyMin"] = float("nan")
        invalid_models.append((invalid_goal, "finite JSON values"))

        for model, message in invalid_models:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                self.model_module.validate_model(model)

    def test_ai_engine_rejects_invalid_model_before_using_it(self):
        model = self.model_module.create_model()
        model["state"].pop("energy")

        with self.assertRaisesRegex(ValueError, "state field 'energy'"):
            self.model_module.AIEngine(model)

    def test_serialize_model_does_not_mutate_model(self):
        model = self.model_module.create_model()
        original_updated_at = model["updatedAt"]

        data = self.model_module.serialize_model(model)

        self.assertEqual(model["updatedAt"], original_updated_at)
        self.assertEqual(
            self.model_module.deserialize_model(data)["updatedAt"], original_updated_at
        )

    def test_deserialize_model_rejects_nonpositive_network_dimensions(self):
        data = self.model_module.serialize_model(self.model_module.create_model())
        version, _, metadata_size, network_size = struct.unpack_from("<HHII", data, 4)
        metadata = json.loads(data[16 : 16 + metadata_size])
        metadata["networkShape"]["inputSize"] = 0
        metadata_bytes = json.dumps(metadata, separators=(",", ":")).encode("utf-8")
        malformed_data = (
            self.model_module.MAGIC
            + struct.pack("<HHII", version, 0, len(metadata_bytes), network_size)
            + metadata_bytes
            + data[16 + metadata_size :]
        )

        with self.assertRaisesRegex(ValueError, "Invalid network shape"):
            self.model_module.deserialize_model(malformed_data)

    def test_deserialize_model_rejects_nonstandard_json_constants(self):
        data = self.model_module.serialize_model(self.model_module.create_model())
        version, _, metadata_size, network_size = struct.unpack_from("<HHII", data, 4)
        metadata = json.loads(data[16 : 16 + metadata_size])
        metadata["state"]["energy"] = float("nan")
        metadata_bytes = json.dumps(metadata, separators=(",", ":")).encode("utf-8")
        malformed_data = (
            self.model_module.MAGIC
            + struct.pack("<HHII", version, 0, len(metadata_bytes), network_size)
            + metadata_bytes
            + data[16 + metadata_size :]
        )

        with self.assertRaisesRegex(ValueError, "Invalid DODL model metadata"):
            self.model_module.deserialize_model(malformed_data)

    def test_create_model_file_writes_deserializable_model(self):
        with tempfile.TemporaryDirectory(prefix="model-tests-") as directory:
            path = os.path.join(directory, "test.dodl")
            model = self.model_module.create_model_file(path)

            with open(path, "rb") as model_file:
                data = model_file.read()

        self.assertEqual(data[:4], self.model_module.MAGIC)
        loaded_model = self.model_module.deserialize_model(data)
        self.assertEqual(loaded_model["version"], model["version"])

    def test_merge_models_interpolates_weights_without_mutating_inputs(self):
        model_a = self.model_module.create_model()
        model_b = self.model_module.create_model()
        network_keys = ("weights1", "bias1", "weights2", "bias2")
        for key in network_keys:
            model_a["network"][key] = self.model_module.array(
                "f", [2] * len(model_a["network"][key])
            )
            model_b["network"][key] = self.model_module.array(
                "f", [6] * len(model_b["network"][key])
            )

        merged = self.model_module.merge_models(model_a, model_b, alpha=0.25)

        for key in network_keys:
            self.assertEqual(set(merged["network"][key]), {3.0})
            self.assertEqual(set(model_a["network"][key]), {2.0})
            self.assertEqual(set(model_b["network"][key]), {6.0})
        self.assertNotEqual(merged["id"], model_a["id"])
        restored = self.model_module.deserialize_model(
            self.model_module.serialize_model(merged)
        )
        self.assertEqual(set(restored["network"]["weights1"]), {3.0})

    def test_merge_models_rejects_incompatible_shapes_and_alpha(self):
        model_a = self.model_module.create_model()
        model_b = self.model_module.create_model()
        model_b["network"]["hiddenSize"] += 1

        with self.assertRaisesRegex(ValueError, "weights1 array lengths"):
            self.model_module.merge_models(model_a, model_b)
        with self.assertRaisesRegex(ValueError, "alpha"):
            self.model_module.merge_models(model_a, model_a, alpha=1.1)

    def test_merge_models_loads_onnx_and_adopts_its_architecture(self):
        def gemm(inputs, output):
            return SimpleNamespace(
                op_type="Gemm",
                input=inputs,
                output=[output],
                attribute=[SimpleNamespace(name="transB", i=1, f=1.0)],
            )

        nodes = [
            gemm(["input", "weights1", "bias1"], "hidden"),
            SimpleNamespace(op_type="Relu", input=["hidden"], output=["activated"]),
            gemm(["activated", "weights2", "bias2"], "output"),
        ]
        initializers = [
            SimpleNamespace(name="weights1", value=[[1, 2, 3], [4, 5, 6]]),
            SimpleNamespace(name="bias1", value=[7, 8]),
            SimpleNamespace(name="weights2", value=[[9, 10], [11, 12]]),
            SimpleNamespace(name="bias2", value=[13, 14]),
        ]
        onnx_module = SimpleNamespace(
            load=lambda path: SimpleNamespace(
                graph=SimpleNamespace(node=nodes, initializer=initializers)
            ),
            numpy_helper=SimpleNamespace(to_array=lambda initializer: initializer.value),
        )
        model_a = self.model_module.create_model()
        for key in ("weights1", "bias1", "weights2", "bias2"):
            model_a["network"][key] = self.model_module.array(
                "f", [2] * len(model_a["network"][key])
            )

        with tempfile.TemporaryDirectory(prefix="onnx-model-tests-") as directory:
            path = os.path.join(directory, "other-model.onnx")
            with open(path, "wb") as model_file:
                model_file.write(b"onnx")
            with patch.dict(sys.modules, {"onnx": onnx_module}):
                merged = self.model_module.merge_models(model_a, path, alpha=0.5)

        network = merged["network"]
        self.assertEqual(
            (network["inputSize"], network["hiddenSize"], network["outputSize"]),
            (3, 2, 2),
        )
        self.assertEqual(list(network["weights1"]), [1.5, 2, 2.5, 3, 3.5, 4])
        self.assertEqual(list(network["weights2"]), [5.5, 6, 6.5, 7])
        engine = self.model_module.AIEngine(merged)
        self.assertEqual(len(engine.encode_input({"type": "user_input", "value": "test"})), 3)
        engine.step({"type": "user_input", "value": "test"})


if __name__ == "__main__":
    unittest.main()
