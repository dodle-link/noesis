import os
import sys
import unittest

CORE_DIRECTORY = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_model_module():
    if CORE_DIRECTORY not in sys.path:
        sys.path.insert(0, CORE_DIRECTORY)
    import model.me
    return model.me


class ModelTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.model_module = load_model_module()

    def _biocomputation_provider(self, endpoint="https://bio.example.test/compute", **kwargs):
        kwargs.setdefault("operation_schemas", {"example": {"type": "object"}})
        return self.model_module.BiocomputationProvider(endpoint, **kwargs)

    def _quantum_provider(self, endpoint="https://quantum.example.test/compute", **kwargs):
        kwargs.setdefault("operation_schemas", {"sample-circuit": {"type": "object"}})
        return self.model_module.QuantumProvider(endpoint, **kwargs)

    def _single_unit_network(self):
        network = self.model_module.TinyNetwork(
            self.model_module.Random(1), input_size=1, hidden_size=1, output_size=1
        )
        network.weights1 = self.model_module.array("f", [1])
        network.bias1 = self.model_module.array("f", [0])
        network.weights2 = self.model_module.array("f", [2])
        network.bias2 = self.model_module.array("f", [0])
        return network
