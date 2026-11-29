import unittest
from unittest.mock import patch

from model_test_support import ModelTestCase


class EngineTests(ModelTestCase):
    def test_safety_rule_wins_over_conflicting_goals_and_rules_across_steps(self):
        model = self.model_module.create_model()
        model["state"].update({"energy": 19, "curiosity": 90, "confidence": 10})
        model["network"]["policyTrained"] = True
        engine = self.model_module.AIEngine(model)
        results = [engine.step(None) for _ in range(4)]
        self.assertEqual([result["action"]["type"] for result in results],
                         ["rest", "explore", "explore", "rest"])
        self.assertEqual([result["workspace"]["decisionSource"] for result in results],
                         ["safety_rule", "rule", "rule", "safety_rule"])
        self.assertEqual([result["state"]["energy"] for result in results], [29, 21, 13, 23])

    def test_ai_engine_does_not_update_untrained_network(self):
        engine = self.model_module.AIEngine()
        input_value = {"type": "user_input", "value": "hello"}
        with patch.object(engine.network, "learn") as learn:
            engine.step(input_value)
        learn.assert_not_called()

    def test_step_returns_independent_pre_and_post_action_snapshots(self):
        engine = self.model_module.AIEngine()
        input_value = {"type": "user_input", "value": "hello"}
        first = engine.step(input_value)
        saved = self.model_module.copy.deepcopy(first)
        input_value["value"] = "changed"
        engine.step({"type": "user_input", "value": "again"})
        self.assertEqual(first, saved)
        self.assertEqual(first["perception"]["state"]["cycle"], 0)
        self.assertEqual(first["state"]["cycle"], 1)
        first["state"]["energy"] = 0
        self.assertNotEqual(engine.state["energy"], 0)

    def test_encode_input_includes_repeatable_text_features(self):
        engine = self.model_module.AIEngine()
        first = {"type": "user_input", "value": "cats are kind"}
        second = {"type": "user_input", "value": "dogs are kind"}

        first_vector = list(engine.encode_input(first))
        second_vector = list(engine.encode_input(second))

        self.assertNotEqual(first_vector, second_vector)
        self.assertEqual(first_vector, list(engine.encode_input(first)))
        self.assertTrue(all(-1 <= value <= 1 for value in first_vector[7:]))

    def test_contextual_features_include_active_goal_and_recalled_actions(self):
        model = self.model_module.create_model()
        model["network"]["featureSchema"] = "action-context-v2"
        engine = self.model_module.AIEngine(model)
        engine.state["confidence"] = 30
        engine.memory.add({"input": {"value": "Study, this!"}, "action": "learn"})
        vector = engine.encode_input({"type": "user_input", "value": "study this"})
        self.assertAlmostEqual(vector[11], 0.2)
        self.assertEqual(vector[14], 1.0)
        self.assertEqual(vector[12], 0.0)

    def test_contextual_step_uses_supplied_workspace_for_interpretation_and_policy(self):
        model = self.model_module.create_model()
        model["network"]["featureSchema"] = "action-context-v2"
        model["network"]["policyTrained"] = True
        engine = self.model_module.AIEngine(model)
        workspace = engine.open_workspace(engine.observe(None), persist=False)
        workspace["memories"] = [{"episode": {"action": "learn"}, "relevance": 1.0}]
        with patch.object(engine.network, "forward", wraps=engine.network.forward) as forward:
            result = engine.step(None, workspace=workspace)
        self.assertEqual(result["workspace"]["decisionSource"], "policy")
        self.assertEqual(forward.call_args_list[0].args[0][14], 1.0)
        self.assertEqual(forward.call_args_list[1].args[0][14], 1.0)

    def test_trained_policy_selects_action_but_explicit_rules_still_override(self):
        model = self.model_module.create_model()
        network = model["network"]
        network["outputSize"] = 4
        network["weights2"] = self.model_module.array("f", [0]) * (
            network["hiddenSize"] * network["outputSize"]
        )
        network["bias2"] = self.model_module.array("f", [0, 0, 2, 0])
        network["policyTrained"] = True
        engine = self.model_module.AIEngine(model)
        engine.state["energy"] = 80
        engine.state["curiosity"] = 60
        engine.state["confidence"] = 50

        learned = engine.step({"type": "user_input", "value": "choose"})
        engine.state["energy"] = 10
        overridden = engine.step({"type": "user_input", "value": "rest"})

        self.assertEqual(learned["action"]["type"], "learn")
        self.assertEqual(overridden["action"]["type"], "rest")

    def test_engine_learns_and_persists_action_outcome_self_model(self):
        engine = self.model_module.AIEngine()

        first = engine.step({"type": "user_input", "value": "hello"})
        second = engine.step({"type": "user_input", "value": "again"})

        self.assertEqual(first["prediction"]["absoluteError"], 2 / 3)
        self.assertEqual(second["prediction"]["absoluteError"], 0)
        self.assertEqual(engine.get_state()["selfModel"]["predictionCount"], 2)
        self.assertEqual(engine.get_state()["selfModel"]["actions"]["observe"]["count"], 2)
        self.assertEqual(first["workspace"]["outcome"]["curiosity"], first["state"]["curiosity"])

        restored = self.model_module.AIEngine.import_model(engine.export_model())
        self.assertEqual(
            restored.get_state()["selfModel"], engine.get_state()["selfModel"]
        )

    def test_engine_initializes_self_model_for_older_state(self):
        model = self.model_module.create_model()
        del model["state"]["selfModel"]
        del model["state"]["workspace"]

        engine = self.model_module.AIEngine(model)

        self.assertEqual(engine.get_state()["selfModel"]["predictionCount"], 0)
        self.assertEqual(engine.get_state()["selfModel"]["actions"], {})
        self.assertEqual(engine.get_state()["workspace"]["focus"], "idle")
        self.assertEqual(engine.get_state()["bioSignals"]["recovery"], 0.5)

        model["state"]["selfModel"] = {"actions": {}}
        engine = self.model_module.AIEngine(model)
        engine.step(None)
        self.assertEqual(engine.get_state()["selfModel"]["predictionCount"], 1)

    def test_engine_broadcasts_cycle_to_persistent_workspace(self):
        model = self.model_module.create_model()
        model["state"]["energy"] = 10
        engine = self.model_module.AIEngine(model)

        result = engine.step({"type": "user_input", "value": "hello"})

        workspace = result["workspace"]
        self.assertEqual(workspace["cycle"], 1)
        self.assertEqual(workspace["focus"], "user_input")
        self.assertEqual(workspace["goal"], "survive")
        self.assertEqual(workspace["intention"], "rest")
        self.assertEqual(workspace["externalInput"], {"type": "user_input", "value": "hello"})
        self.assertEqual(workspace["internalState"]["energy"], 10)
        self.assertIn("bioSignals", workspace["internalState"])
        self.assertEqual(workspace["outcome"]["energy"], 20)
        self.assertEqual(
            workspace["predictionError"], result["prediction"]["absoluteError"]
        )
        self.assertEqual(workspace["broadcast"]["goal"], "survive")
        self.assertEqual(workspace["broadcast"]["intention"], "rest")
        self.assertEqual(workspace["broadcast"]["bioSignals"], engine.get_state()["bioSignals"])

        restored = self.model_module.AIEngine.import_model(engine.export_model())
        self.assertEqual(restored.get_state()["workspace"], workspace)

    def test_present_self_tracks_current_input_and_pre_action_state(self):
        engine = self.model_module.AIEngine()
        input_value = {"type": "user_input", "value": "hello"}
        first = engine.step(input_value)
        present = first["workspace"]["presentSelf"]

        self.assertEqual(present["here"]["input"], input_value)
        self.assertEqual(present["now"], {"timestamp": first["perception"]["timestamp"], "cycle": 1})
        self.assertEqual(present["self"]["energy"], first["perception"]["state"]["energy"])
        self.assertEqual(present["self"]["bioSignals"], first["workspace"]["internalState"]["bioSignals"])
        self.assertEqual(present, first["workspace"]["broadcast"]["presentSelf"])
        self.assertIsNone(present["self"]["lastAction"])

        saved = self.model_module.copy.deepcopy(present)
        input_value["value"] = "changed"
        second = engine.step(None)
        self.assertEqual(present, saved)
        self.assertIsNone(second["workspace"]["presentSelf"]["here"]["input"])
        self.assertEqual(second["workspace"]["presentSelf"]["now"]["cycle"], 2)
        self.assertEqual(second["workspace"]["presentSelf"]["self"]["lastAction"], first["action"]["type"])
        restored = self.model_module.AIEngine.import_model(engine.export_model())
        self.assertEqual(restored.get_state()["workspace"]["presentSelf"], second["workspace"]["presentSelf"])

    def test_present_self_uses_current_observation_with_supplied_workspace(self):
        engine = self.model_module.AIEngine()
        workspace = engine.open_workspace(engine.observe({"type": "old"}), persist=False)
        engine.state["energy"] = 42

        result = engine.step({"type": "new"}, workspace=workspace)

        present = result["workspace"]["presentSelf"]
        self.assertEqual(present["here"]["input"], {"type": "new"})
        self.assertEqual(present["self"]["energy"], 42)
        self.assertNotIn("presentSelf", workspace)

    def test_workspace_goal_guides_learning_when_rules_only_observe(self):
        model = self.model_module.create_model()
        model["state"]["confidence"] = 20
        model["goals"] = [
            {"id": "learn", "priority": 40, "target": {"confidenceMin": 50}}
        ]
        engine = self.model_module.AIEngine(model)

        result = engine.step({"type": "user_input", "value": "learn"})

        self.assertEqual(result["workspace"]["goal"], "learn")
        self.assertEqual(result["action"]["type"], "learn")
        self.assertEqual(result["workspace"]["broadcast"]["outcome"]["confidence"], 25)

    def test_goal_selection_uses_learned_action_outcomes(self):
        model = self.model_module.create_model()
        model["state"]["confidence"] = 20
        model["goals"] = [{"id": "learn", "priority": 40, "target": {"confidenceMin": 50}}]
        model["state"]["selfModel"]["actions"] = {
            "observe": {"count": 4, "meanDelta": {"energy": -1, "curiosity": 0, "confidence": 8}},
            "learn": {"count": 4, "meanDelta": {"energy": -3, "curiosity": 0, "confidence": 0}},
        }
        engine = self.model_module.AIEngine(model)

        result = engine.step({"type": "user_input", "value": "learn"})

        self.assertEqual(result["action"]["type"], "observe")
        self.assertEqual(result["workspace"]["prediction"]["confidence"], 28)
        self.assertEqual(result["workspace"]["candidates"][0]["action"], "learn")
        self.assertEqual(result["workspace"]["broadcast"]["candidates"], result["workspace"]["candidates"])

    def test_recalled_episode_changes_prediction_informed_choice(self):
        model = self.model_module.create_model()
        model["state"]["confidence"] = 20
        model["goals"] = [{"id": "learn", "priority": 40, "target": {"confidenceMin": 50}}]
        model["state"]["selfModel"]["actions"] = {
            "observe": {"count": 4, "meanDelta": {"energy": -1, "curiosity": 0, "confidence": 2}},
            "learn": {"count": 4, "meanDelta": {"energy": -3, "curiosity": 0, "confidence": 8}},
        }
        engine = self.model_module.AIEngine(model)
        engine.memory.add({"input": {"type": "user_input", "value": "special topic"},
                           "action": "observe", "previousState": {"energy": 72, "curiosity": 50, "confidence": 20},
                           "outcome": {"energy": 71, "curiosity": 50, "confidence": 32}})
        workspace = engine.open_workspace(engine.observe({"type": "user_input", "value": "special topic"}))
        self.assertEqual(engine.select_predicted_action(), "learn")
        self.assertEqual(engine.select_predicted_action(workspace), "observe")

    def test_bio_signals_gate_goal_actions_and_remain_bounded(self):
        model = self.model_module.create_model()
        model["state"]["curiosity"] = 0
        model["state"]["bioSignals"]["novelty"] = 0.5
        model["goals"] = [
            {"id": "explore", "priority": 50, "target": {"curiosityMin": 60}}
        ]
        engine = self.model_module.AIEngine(model)

        result = engine.step({"type": "user_input", "value": "new input"})

        self.assertEqual(result["workspace"]["goal"], "explore")
        self.assertEqual(result["action"]["type"], "explore")
        for _ in range(20):
            engine.step({"type": "user_input", "value": "more input"})

        signals = engine.get_state()["bioSignals"]
        self.assertTrue(all(0 <= value <= 1 for value in signals.values()))
        restored = self.model_module.AIEngine.import_model(engine.export_model())
        self.assertEqual(restored.get_state()["bioSignals"], signals)

    def test_high_stress_suppresses_workspace_guided_exploration(self):
        model = self.model_module.create_model()
        model["state"]["curiosity"] = 0
        model["state"]["bioSignals"]["stress"] = 0.95
        model["goals"] = [
            {"id": "explore", "priority": 50, "target": {"curiosityMin": 60}}
        ]
        engine = self.model_module.AIEngine(model)

        result = engine.step({"type": "user_input", "value": "new input"})

        self.assertEqual(result["workspace"]["goal"], "explore")
        self.assertEqual(result["action"]["type"], "observe")


if __name__ == "__main__":
    unittest.main()
