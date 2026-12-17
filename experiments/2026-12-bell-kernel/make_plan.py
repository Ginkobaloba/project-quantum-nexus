"""Builds plan.json: the fixed datasets, angles and shot counts for the hardware run.

Everything random is seeded, and the plan is written before any hardware time is
spent, so the hardware run cannot be tuned after seeing its own results.
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import numpy as np
from ibm_runner_circuits import feature_map_state  # noqa: E402  (small shared helper)
from qiskit.quantum_info import random_unitary
from sklearn.datasets import make_moons

HERE = Path(__file__).resolve().parent


def adhoc_dataset(n_train: int, n_test: int, seed: int, gap: float = 0.3):
    """Havlicek-style data: the label is the sign of a hidden observable measured
    on the feature-map state. This is built to suit the quantum kernel."""
    rng = np.random.default_rng(seed)
    v = random_unitary(4, seed=seed).data
    zz = np.diag([1, -1, -1, 1]).astype(complex)
    obs = v.conj().T @ zz @ v
    need = {1: (n_train + n_test) // 2, -1: (n_train + n_test) // 2}
    xs, ys = [], []
    while need[1] or need[-1]:
        x = rng.uniform(0, 2 * math.pi, size=2)
        psi = feature_map_state(x)
        val = float(np.real(np.vdot(psi, obs @ psi)))
        if abs(val) < gap:
            continue
        lab = 1 if val > 0 else -1
        if need[lab]:
            need[lab] -= 1
            xs.append(x)
            ys.append(lab)
    return split(np.array(xs), np.array(ys), n_train, n_test, rng)


def moons_dataset(n_train: int, n_test: int, seed: int, scale: float):
    rng = np.random.default_rng(seed)
    x, y = make_moons(n_samples=n_train + n_test, noise=0.15, random_state=seed)
    x = (x - x.min(0)) / (x.max(0) - x.min(0)) * scale
    y = np.where(y == 1, 1, -1)
    return split(x, y, n_train, n_test, rng)


def split(x, y, n_train, n_test, rng):
    """Balanced split."""
    tr, te = [], []
    for lab in (1, -1):
        idx = rng.permutation(np.where(y == lab)[0])
        tr += list(idx[: n_train // 2])
        te += list(idx[n_train // 2 : n_train // 2 + n_test // 2])
    tr, te = rng.permutation(tr), rng.permutation(te)
    r = lambda a: [[round(float(v), 4) for v in row] for row in a]  # noqa: E731
    return {
        "X_train": r(x[tr]),
        "y_train": [int(v) for v in y[tr]],
        "X_test": r(x[te]),
        "y_test": [int(v) for v in y[te]],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n-train", type=int, default=20)
    ap.add_argument("--n-test", type=int, default=40)
    ap.add_argument("--kernel-shots", type=int, default=384)
    ap.add_argument("--seed", type=int, default=20261217)
    ap.add_argument("--moons-scale", type=float, default=math.pi)
    ap.add_argument("--out", default=str(HERE / "plan.json"))
    a = ap.parse_args()
    n = 17
    plan = {
        "created": "2026-12-17",
        "seed": a.seed,
        "kernel_shots": a.kernel_shots,
        "kernel_cal_repeats": 6,
        "kernel_chunk": 250,
        "bell": {
            "shots": 1000,
            "sweep_thetas": [round(2 * math.pi * k / (n - 1), 6) for k in range(n)],
            # theta = +pi/4 maximises S1 = E_ZZ - E_ZX + E_XZ + E_XX for this circuit (checked in analysis.py)
            "headline_theta": round(math.pi / 4, 6),
            "headline_repeats": 6,
            "cal_repeats": 3,
        },
        "moons_scale": a.moons_scale,
        "datasets": {
            "adhoc": adhoc_dataset(a.n_train, a.n_test, a.seed),
            "moons": moons_dataset(a.n_train, a.n_test, a.seed, a.moons_scale),
        },
    }
    Path(a.out).write_text(json.dumps(plan))
    print("wrote", a.out)


if __name__ == "__main__":
    main()
