import unittest
from unittest.mock import patch

from model_test_support import ModelTestCase


class MemoryAndRulesTests(ModelTestCase):
    def test_memory_recall_normalizes_case_and_punctuation(self):
        memory = self.model_module.MemoryStore()
        memory.add({"input": {"value": "Hello, WORLD!"}, "action": "observe"})
        matches = memory.recall({"value": "hello world"})
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["relevance"], 1.0)

    def test_memory_recall_weights_rare_terms_and_evaluates_labeled_queries(self):
        memory = self.model_module.MemoryStore()
        for text in ("common rare", "common other", "common unrelated", "common"):
            memory.add({"input": {"value": text}, "action": "observe"})
        relevant_id = memory.items[0]["id"]
        matches = memory.recall({"value": "common rare"})
        self.assertEqual(matches[0]["episode"]["id"], relevant_id)
        metrics = self.model_module.evaluate_memory_retrieval(memory, [
            {"input": {"value": "common rare"}, "relevant_ids": [relevant_id]},
            {"input": {"value": "missing"}, "relevant_ids": [relevant_id]},
        ], count=1)
        self.assertEqual(metrics["recall"], 0.5)
        self.assertEqual(metrics["mrr"], 0.5)
        with self.assertRaisesRegex(ValueError, "exist"):
            self.model_module.evaluate_memory_retrieval(memory, [{"relevant_ids": ["missing"]}])
        ranking = self.model_module.MemoryStore()
        for text in ("rare", "common other", "common unrelated", "common"):
            ranking.add({"input": {"value": text}})
        self.assertEqual(ranking.recall({"value": "common rare"})[0]["episode"]["id"], ranking.items[0]["id"])

    def test_memory_evaluation_measures_irrelevant_matches(self):
        memory = self.model_module.MemoryStore()
        memory.add({"input": {"value": "billing question"}})
        metrics = self.model_module.evaluate_memory_retrieval(memory, [
            {"input": {"value": "billing unrelated"}, "relevant_ids": []},
            {"input": {"value": "missing"}, "relevant_ids": []},
            {"input": {"value": "payment issue"}, "relevant_ids": [memory.items[0]["id"]]},
        ])
        self.assertEqual(metrics["false_positive_rate"], 0.5)
        self.assertEqual(metrics["negative_queries"], 2)
        self.assertEqual(metrics["positive_queries"], 1)
        self.assertEqual(metrics["recall"], 0)
        negative_only = self.model_module.evaluate_memory_retrieval(memory, [{"input": None, "relevant_ids": []}])
        self.assertIsNone(negative_only["recall"])
        self.assertIsNone(negative_only["mrr"])

    def test_safety_rules_precede_and_are_not_adapted(self):
        model = self.model_module.create_model()
        safety = model["rules"][0]
        competing = model["rules"][1]
        competing["condition"] = {"type": "always"}
        competing["priority"] = 1000
        engine = self.model_module.AIEngine(model)
        engine.state["energy"] = 10
        self.assertEqual(engine.step(None)["action"]["type"], "rest")
        for _ in range(20):
            engine.rules.reward(safety["id"], -1)
        engine.rules.evolve()
        self.assertEqual((safety["priority"], safety["success"], safety["failure"]), (100, 0, 0))
        self.assertTrue(safety["enabled"])
        safety["enabled"] = False
        with self.assertRaisesRegex(ValueError, "invalid rule"):
            self.model_module.validate_model(model)

    def test_memory_recall_matches_word_forms_and_prefers_phrases(self):
        memory = self.model_module.MemoryStore()
        memory.add({"input": {"value": "learning rules quickly"}})
        matches = memory.recall({"value": "learned rule"})
        self.assertEqual(len(matches), 1)
        phrases = self.model_module.MemoryStore()
        phrases.add({"input": {"value": "apple red pie"}})
        phrases.add({"input": {"value": "red apple pie"}})
        self.assertEqual(phrases.recall({"value": "red apple"})[0]["episode"]["id"], phrases.items[1]["id"])

    def test_memory_retrieval_benchmark_stays_accurate(self):
        memory = self.model_module.MemoryStore()
        for text in (
            "reset my account password",
            "billing invoice was charged twice",
            "cannot login to the app",
            "how to export data to csv",
        ):
            memory.add({"input": {"value": text}})
        ids = [item["id"] for item in memory.items]
        metrics = self.model_module.evaluate_memory_retrieval(memory, [
            {"input": {"value": "password reset"}, "relevant_ids": [ids[0]]},
            {"input": {"value": "charged twice on invoice"}, "relevant_ids": [ids[1]]},
            {"input": {"value": "login problems"}, "relevant_ids": [ids[2]]},
            {"input": {"value": "exporting data"}, "relevant_ids": [ids[3]]},
            {"input": {"value": "weather forecast"}, "relevant_ids": []},
        ], count=1)
        self.assertEqual(metrics["recall"], 1.0)
        self.assertEqual(metrics["mrr"], 1.0)
        self.assertEqual(metrics["false_positive_rate"], 0.0)

    def test_memory_eviction_uses_reward_and_recency_when_importance_ties(self):
        memory = self.model_module.MemoryStore()
        with patch.dict(self.model_module.CONFIG, {"MEMORY_LIMIT": 3}):
            for action, reward in (("rewarded", 1), ("punished", -1), ("neutral", 0), ("latest", 0)):
                memory.add({"action": action, "reward": reward, "importance": 50})
        self.assertEqual(
            [item["action"] for item in memory.items], ["rewarded", "neutral", "latest"]
        )

    def test_memory_limit_evicts_low_importance_without_reordering_recent_items(self):
        memory = self.model_module.MemoryStore()
        with patch.dict(self.model_module.CONFIG, {"MEMORY_LIMIT": 3}):
            for action, importance in (
                ("old-low", 1),
                ("old-high", 100),
                ("middle", 50),
                ("latest", 10),
            ):
                memory.add({"action": action, "importance": importance})

        self.assertEqual(
            [item["action"] for item in memory.get_recent(10)],
            ["old-high", "middle", "latest"],
        )
        self.assertEqual(
            [item["action"] for item in memory.get_recent(2)], ["middle", "latest"]
        )

    def test_behavior_engine_respects_outer_branch_around_nested_if(self):
        program = [
            ["READ", "energy"],
            ["LESS_THAN", 20],
            ["IF"],
            ["READ", "curiosity"],
            ["GREATER_THAN", 70],
            ["IF"],
            ["ACTION", "explore"],
            ["ELSE"],
            ["ACTION", "rest"],
            ["END"],
            ["ELSE"],
            ["ACTION", "observe"],
            ["END"],
        ]

        action = self.model_module.BehaviorEngine(program).run(
            {"energy": 50, "curiosity": 80}
        )

        self.assertEqual(action, "observe")


if __name__ == "__main__":
    unittest.main()
