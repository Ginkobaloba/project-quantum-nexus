"""Exact (noise-free) helpers shared by make_plan.py and analysis.py.

Uses the same feature map as ibm_runner.py, simulated as a statevector.
"""

from __future__ import annotations

import math

import numpy as np
from qiskit import QuantumCircuit
from qiskit.quantum_info import Statevector


def feature_map_circuit(x, reps: int = 2) -> QuantumCircuit:
    x0, x1 = float(x[0]), float(x[1])
    p = [2 * x0, 2 * x1, 2 * (math.pi - x0) * (math.pi - x1)]
    qc = QuantumCircuit(2)
    for _ in range(reps):
        qc.h(0)
        qc.h(1)
        qc.p(p[0], 0)
        qc.p(p[1], 1)
        qc.cx(0, 1)
        qc.p(p[2], 1)
        qc.cx(0, 1)
    return qc


def feature_map_state(x) -> np.ndarray:
    return Statevector(feature_map_circuit(x)).data


def ideal_kernel(xa, xb) -> np.ndarray:
    sa = np.array([feature_map_state(x) for x in xa])
    sb = np.array([feature_map_state(x) for x in xb])
    return np.abs(sa.conj() @ sb.T) ** 2
