# Copyright (c) Napol Thanarangkaun
# Licensed under the MIT License - See LICENSE file for details

import math
from array import array

from .model_utils import clamp


def _pixel_training_example(random):
    x = random.next()
    y = random.next()
    velocity_x = random.float(-1, 1)
    velocity_y = random.float(-1, 1)
    has_pointer = 1 if random.next() < 0.8 else 0
    if has_pointer:
        pointer_x = random.next()
        pointer_y = random.next()
        pointer_dx = pointer_x - x
        pointer_dy = (pointer_y - y) * 0.7
    else:
        pointer_dx = 0
        pointer_dy = 0
    excitement = random.next()
    inputs = array(
        "f",
        [x, y, velocity_x, velocity_y, pointer_dx, pointer_dy, has_pointer, excitement],
    )

    distance = math.hypot(pointer_dx, pointer_dy)
    steering_x = -velocity_x * 0.04
    steering_y = -velocity_y * 0.04
    if has_pointer and distance < 0.3 and distance > 0:
        strength = (0.3 - distance) / 0.3 * (0.65 + excitement * 0.35)
        steering_x -= pointer_dx / distance * strength
        steering_y -= pointer_dy / distance * strength
    if x < 0.08:
        steering_x += (0.08 - x) / 0.08 * 0.8
    elif x > 0.92:
        steering_x -= (x - 0.92) / 0.08 * 0.8
    if y < 0.08:
        steering_y += (0.08 - y) / 0.08 * 0.8
    elif y > 0.92:
        steering_y -= (y - 0.92) / 0.08 * 0.8
    targets = array("f", [clamp(steering_x, -1, 1), clamp(steering_y, -1, 1)])
    return inputs, targets


def _pixel_validation_metrics(network, examples):
    squared_errors = [0.0] * network.output_size
    absolute_errors = [0.0] * network.output_size
    for inputs, targets in examples:
        outputs = network.forward(inputs)["output"]
        for index in range(network.output_size):
            error = outputs[index] - targets[index]
            squared_errors[index] += error * error
            absolute_errors[index] += abs(error)
    sample_count = len(examples)
    mse = sum(squared_errors) / (sample_count * network.output_size)
    return {
        "mse": mse,
        "mae_x": absolute_errors[0] / sample_count,
        "mae_y": absolute_errors[1] / sample_count,
    }
