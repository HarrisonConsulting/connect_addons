# -*- coding: utf-8 -*-
"""Adam over a dictionary of parameter arrays."""
import numpy as np


class Adam:

    def __init__(self, params, lr=3e-3, beta1=0.9, beta2=0.999, eps=1e-8, decay=1e-4):
        self.lr, self.beta1, self.beta2, self.eps, self.decay = lr, beta1, beta2, eps, decay
        self.step_count = 0
        self.first = {name: np.zeros_like(value) for name, value in params.items()}
        self.second = {name: np.zeros_like(value) for name, value in params.items()}

    def step(self, params, grads):
        """Update ``params`` in place; biases are not decayed."""
        self.step_count += 1
        scale = (self.lr * np.sqrt(1 - self.beta2 ** self.step_count)
                 / (1 - self.beta1 ** self.step_count))
        for name, value in params.items():
            grad = grads[name]
            if self.decay and value.ndim > 1:
                grad = grad + self.decay * value
            self.first[name] += (1 - self.beta1) * (grad - self.first[name])
            self.second[name] += (1 - self.beta2) * (grad * grad - self.second[name])
            value -= (scale * self.first[name]
                      / (np.sqrt(self.second[name]) + self.eps)).astype(value.dtype)
