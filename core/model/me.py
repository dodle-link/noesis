#!/usr/bin/env python3
# Copyright (c) Napol Thanarangkaun
# Licensed under the MIT License - See LICENSE file for details

from array import array
import argparse
import copy
import json
import math
import os
import secrets
import tempfile
import time

try:
    from .model_config import CONFIG, HEADER_SIZE, MAGIC
    from .model_formats import (
        decode_model_from_storage,
        deserialize_model,
        encode_model_for_storage,
        load_stored_model,
        save_stored_model,
        serialize_gguf_model,
        serialize_model,
        validate_model,
    )
    from .model_memory import MemoryStore, evaluate_memory_retrieval
    from .model_network import TinyNetwork, softmax
    from .model_providers import (
        BiocomputationProvider,
        BiocomputationProviderError,
        LLMProvider,
        LLMProviderError,
        normalize_provider_response,
    )
    from .model_rules import BehaviorEngine, RuleEngine, _js_number
    from .model_utils import Random, clamp, now, random_float, random_int, uuid_bytes
except ImportError:  # run as a script from core/model
    from model_config import CONFIG, HEADER_SIZE, MAGIC
    from model_formats import (
        decode_model_from_storage,
        deserialize_model,
        encode_model_for_storage,
        load_stored_model,
        save_stored_model,
        serialize_gguf_model,
        serialize_model,
        validate_model,
    )
    from model_memory import MemoryStore, evaluate_memory_retrieval
    from model_network import TinyNetwork, softmax
    from model_providers import (
        BiocomputationProvider,
        BiocomputationProviderError,
        LLMProvider,
        LLMProviderError,
        normalize_provider_response,
    )
    from model_rules import BehaviorEngine, RuleEngine, _js_number
    from model_utils import Random, clamp, now, random_float, random_int, uuid_bytes

# Re-exports keep the historical `me` import surface stable after the module split.
try:
    from .model_engine import (  # noqa: F401
        AIEngine,
        _write_model_artifacts,
        create_gguf_model_file,
        create_model,
        create_model_file,
        load_model_file,
        merge_models,
    )
    from .model_state import *  # noqa: F401,F403
    from .model_training import *  # noqa: F401,F403
    from .model_training import (  # noqa: F401
        _action_policy_example,
        _action_policy_held_out_examples,
        _action_policy_metrics,
        _action_policy_target,
        _action_policy_validation_examples,
        _network_from_model,
        _pixel_training_example,
        _pixel_validation_metrics,
    )
except ImportError:  # run as a script from core/model
    from model_engine import (  # noqa: F401
        AIEngine,
        _write_model_artifacts,
        create_gguf_model_file,
        create_model,
        create_model_file,
        load_model_file,
        merge_models,
    )
    from model_state import *  # noqa: F401,F403
    from model_training import *  # noqa: F401,F403
    from model_training import (  # noqa: F401
        _action_policy_example,
        _action_policy_held_out_examples,
        _action_policy_metrics,
        _action_policy_target,
        _action_policy_validation_examples,
        _network_from_model,
        _pixel_training_example,
        _pixel_validation_metrics,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Create or train a Noesis model.")
    training_modes = parser.add_mutually_exclusive_group()
    training_modes.add_argument(
        "--train-pixel",
        action="store_true",
        help="Train a pixel steering model and write noe-pixel-model.dodl.",
    )
    training_modes.add_argument(
        "--train-actions",
        action="store_true",
        help="Train an action-selection model and write noe-action-model.dodl.",
    )
    training_modes.add_argument("--train-demonstrations", metavar="JSON", help="Train from demonstration splits in a JSON file.")
    training_modes.add_argument(
        "--train-outcomes", action="store_true",
        help="Fine-tune the trained policy in --model from its recorded outcomes and write --output.",
    )
    training_modes.add_argument("--evaluate-scenarios", metavar="JSON", help="Evaluate scenario objects from a JSON file.")
    training_modes.add_argument("--evaluate-outcomes", metavar="JSON", help="Evaluate application outcome records from a JSON file.")
    training_modes.add_argument("--evaluate-memory", metavar="JSON", help="Evaluate retrieval queries from a JSON file.")
    parser.add_argument("--samples", type=int, default=1200)
    parser.add_argument("--epochs", type=int, default=12)
    parser.add_argument("--patience", type=int, default=4)
    parser.add_argument("--batch-size", type=int, default=1, help="Mini-batch size for --train-actions.")
    parser.add_argument("--optimizer", choices=("sgd", "adam"), default="sgd", help="Optimizer for --train-actions.")
    parser.add_argument("--seed", type=int)
    parser.add_argument("--output")
    parser.add_argument("--model", default="noe-model.dodl", help="Model file for scenario or memory evaluation.")
    arguments = parser.parse_args()

    output_path = "noe-model.dodl"
    if arguments.train_demonstrations:
        with open(arguments.train_demonstrations, encoding="utf-8") as source:
            dataset = json.load(source)
        if not isinstance(dataset, dict) or set(dataset) - {"training", "validation", "test_scenarios"} or not {"training", "validation"} <= set(dataset):
            parser.error("demonstrations JSON requires training and validation lists and optional test_scenarios")
        output_path = arguments.output or "noe-demonstration-model.dodl"
        _, report = train_action_model_from_episodes(
            output_path, dataset["training"], dataset["validation"],
            test_scenarios=dataset.get("test_scenarios"), epochs=arguments.epochs,
            seed=arguments.seed if arguments.seed is not None else 1,
        )
        print(json.dumps(report, indent=2, allow_nan=False))
    elif arguments.evaluate_scenarios or arguments.evaluate_outcomes or arguments.evaluate_memory:
        dataset_path = arguments.evaluate_scenarios or arguments.evaluate_outcomes or arguments.evaluate_memory
        with open(dataset_path, encoding="utf-8") as source:
            dataset = json.load(source)
        if arguments.evaluate_scenarios:
            report = evaluate_action_scenarios(arguments.model, dataset)
        elif arguments.evaluate_outcomes:
            report = evaluate_task_outcomes(dataset)
        else:
            report = evaluate_memory_retrieval(MemoryStore(load_model_file(arguments.model)["memory"]), dataset)
        print(json.dumps(report, indent=2, allow_nan=False))
    elif arguments.train_outcomes:
        output_path = arguments.output or "noe-outcome-model.dodl"
        _, report = train_action_model_from_outcomes(
            arguments.model, path=output_path,
            seed=arguments.seed if arguments.seed is not None else 1,
        )
        print(json.dumps(report, indent=2, allow_nan=False))
        print(f"Outcome-tuned model written: {output_path}")
    elif arguments.train_actions:
        output_path = arguments.output or "noe-action-model.dodl"

        def report_action_metrics(epoch, metrics):
            action_accuracy = " ".join(
                f"{label}={accuracy:.3f}"
                for label, accuracy in metrics["per_action_accuracy"].items()
            )
            print(
                f"epoch {epoch}: validation_accuracy={metrics['accuracy']:.3f} "
                f"baseline_accuracy={metrics['baseline_accuracy']:.3f} "
                f"validation_mse={metrics['mse']:.6f} "
                f"per_action_accuracy[{action_accuracy}]"
            )

        model = train_action_model(
            output_path,
            sample_count=arguments.samples,
            epochs=arguments.epochs,
            seed=arguments.seed,
            patience=arguments.patience,
            metrics_callback=report_action_metrics,
            batch_size=arguments.batch_size,
            optimizer=arguments.optimizer,
        )
        held_out_metrics = evaluate_action_model(model)["held_out"]
        held_out_accuracy = " ".join(
            f"{label}={accuracy:.3f}"
            for label, accuracy in held_out_metrics["per_action_accuracy"].items()
        )
        print(
            f"held_out_accuracy={held_out_metrics['accuracy']:.3f} "
            f"rule_baseline_accuracy={held_out_metrics['rule_baseline_accuracy']:.3f} "
            f"per_action_accuracy[{held_out_accuracy}]"
        )
        print(f"Action model trained: {output_path}")
        gguf_output_path = os.path.splitext(output_path)[0] + ".F32.gguf"
        print(f"GGUF model file created: {gguf_output_path}")
    elif arguments.train_pixel:
        output_path = arguments.output or "noe-pixel-model.dodl"

        def report_metrics(epoch, metrics):
            print(
                f"epoch {epoch}: validation_mse={metrics['mse']:.6f} "
                f"x_mae={metrics['mae_x']:.6f} y_mae={metrics['mae_y']:.6f}"
            )

        train_pixel_model(
            output_path,
            sample_count=arguments.samples,
            epochs=arguments.epochs,
            seed=arguments.seed,
            patience=arguments.patience,
            metrics_callback=report_metrics,
        )
        gguf_output_path = os.path.splitext(output_path)[0] + ".F32.gguf"
        print(f"Pixel control model trained: {output_path}")
        print(f"GGUF model file created: {gguf_output_path}")
    else:
        model = create_model_file(output_path, arguments.seed)
        print(f"Model file created: {output_path}")
        gguf_output_path = "noe-model.F32.gguf"
        create_gguf_model_file(gguf_output_path, model)
        print(f"GGUF model file created: {gguf_output_path}")
