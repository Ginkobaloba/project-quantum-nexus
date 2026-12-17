"""Turns raw runner output into numbers: CHSH values and classifier accuracies.

  python analysis.py --results results          # hardware
  python analysis.py --results sim_torino       # local noisy simulation

Writes <results>/analysis.json. Charts are made separately by charts.py.
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import numpy as np
from ibm_runner_circuits import ideal_kernel
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import GridSearchCV, StratifiedKFold
from sklearn.svm import SVC

HERE = Path(__file__).resolve().parent
CAL_STATES = ("00", "01", "10", "11")  # state[0] = qubit 0, state[1] = qubit 1
PARITY = np.array([1, -1, -1, 1])  # outcome index v = 2*bit(q1) + bit(q0)


def assignment_matrix(cal: dict) -> np.ndarray:
    """A[measured, prepared], both indexed as v = 2*q1 + q0."""
    a = np.zeros((4, 4))
    for st in CAL_STATES:
        v = int(st[0]) + 2 * int(st[1])
        a[:, v] = cal[st]
    return a


def mitigate(p: np.ndarray, a: np.ndarray) -> np.ndarray:
    """Readout correction by least squares, clipped back to a probability vector."""
    q, *_ = np.linalg.lstsq(a, np.asarray(p).T, rcond=None)
    q = np.clip(q.T, 0, None)
    return q / q.sum(axis=-1, keepdims=True)


def wilson(k: int, n: int, z: float = 1.96):
    ph = k / n
    d = 1 + z * z / n
    c = (ph + z * z / (2 * n)) / d
    h = z * math.sqrt(ph * (1 - ph) / n + z * z / (4 * n * n)) / d
    return [round(c - h, 3), round(c + h, 3)]


# ---------------------------------------------------------------- Bell
def chsh(e: dict) -> tuple[float, float]:
    s1 = e["ZZ"] - e["ZX"] + e["XZ"] + e["XX"]
    s2 = e["ZZ"] + e["ZX"] - e["XZ"] + e["XX"]
    return s1, s2


def analyze_bell(d: dict) -> dict:
    a = assignment_matrix(d["cal"])
    shots = d["shots"]
    n_sweep = d["n_sweep"]
    thetas = d["thetas"]
    out = {
        "thetas": thetas[:n_sweep],
        "shots_per_point": shots,
        "backend": d.get("backend"),
        "job_id": d.get("job_id"),
        "qubits": d.get("qubits"),
        "usage_seconds": d.get("usage_seconds"),
        "cal": d["cal"],
    }
    for tag, fix in (("raw", lambda p: p), ("mitigated", lambda p: mitigate(p, a))):
        probs = {b: fix(np.array(d["bell"][b])) for b in d["bell"]}
        e = {b: probs[b] @ PARITY for b in probs}
        # sweep
        s1, s2 = chsh({b: e[b][:n_sweep] for b in e})
        var = sum((1 - e[b][:n_sweep] ** 2) / shots for b in e)
        out[tag] = {
            "S1": s1.round(4).tolist(),
            "S2": s2.round(4).tolist(),
            "S_err": np.sqrt(var).round(4).tolist(),
            "E": {b: e[b][:n_sweep].round(4).tolist() for b in e},
        }
        # headline: every measurement taken at the headline angle (repeats + the sweep point)
        ht = thetas[n_sweep]
        idx = [i for i, t in enumerate(thetas) if abs(t - ht) < 1e-6]
        n = shots * len(idx)
        eh = {b: float(np.mean(e[b][idx])) for b in e}
        s = chsh(eh)[0]
        err = math.sqrt(sum((1 - eh[b] ** 2) / n for b in eh))
        out[tag]["headline"] = {
            "theta": ht,
            "shots_per_setting": n,
            "E": {b: round(v, 4) for b, v in eh.items()},
            "S": round(s, 4),
            "S_err": round(err, 4),
            "sigma_above_2": round((s - 2) / err, 1),
        }
    out["ideal_S"] = round(2 * math.sqrt(2), 4)
    return out


# ---------------------------------------------------------------- kernels
def kernel_matrices(name: str, results: Path, plan: dict, use: str):
    ds = plan["datasets"][name]
    ntr, nte = len(ds["X_train"]), len(ds["X_test"])
    mats, info = {}, {}
    for part in ("train", "test"):
        d = json.loads((results / f"{name}_{part}.json").read_text())
        p = np.array(d["kernel_p"])
        if use == "mitigated":
            p = mitigate(p, assignment_matrix(d["cal"]))
        p00 = p[:, 0]
        if part == "train":
            k = np.zeros((ntr, ntr))
            for (i, j), v in zip(d["pairs"], p00):
                k[i, j] = k[j, i] = v
        else:
            k = np.zeros((nte, ntr))
            for (i, j), v in zip(d["pairs"], p00):
                k[i, j] = v
        mats[part] = k
        info[part] = {
            "job_id": d.get("job_id"),
            "usage_seconds": d.get("usage_seconds"),
            "shots": d["shots"],
            "depth": d["meta"].get("kernel_depth"),
            "ops": d["meta"].get("kernel_ops"),
            "cal": d["cal"],
        }
    return mats, info


def acc(model, xtr, ytr, xte, yte) -> dict:
    model.fit(xtr, ytr)
    pred = model.predict(xte)
    k = int((pred == yte).sum())
    return {
        "correct": k,
        "n": len(yte),
        "accuracy": round(k / len(yte), 3),
        "ci95": wilson(k, len(yte)),
        "pred": pred.tolist(),
    }


def tuned_rbf() -> GridSearchCV:
    grid = {"C": [0.1, 1, 10, 100], "gamma": [0.01, 0.1, 1, 10]}
    return GridSearchCV(
        SVC(kernel="rbf"), grid, cv=StratifiedKFold(5, shuffle=True, random_state=0)
    )


def tuned_precomputed() -> GridSearchCV:
    return GridSearchCV(
        SVC(kernel="precomputed"),
        {"C": [0.1, 1, 10, 100]},
        cv=StratifiedKFold(5, shuffle=True, random_state=0),
    )


def analyze_dataset(name: str, results: Path, plan: dict) -> dict:
    ds = plan["datasets"][name]
    xtr, ytr = np.array(ds["X_train"]), np.array(ds["y_train"])
    xte, yte = np.array(ds["X_test"]), np.array(ds["y_test"])
    kid_tr, kid_te = ideal_kernel(xtr, xtr), ideal_kernel(xte, xtr)
    out = {"n_train": len(ytr), "n_test": len(yte), "models": {}}
    out["models"]["classical_rbf_svm"] = acc(tuned_rbf(), xtr, ytr, xte, yte)
    out["models"]["classical_logistic"] = acc(LogisticRegression(), xtr, ytr, xte, yte)
    out["models"]["quantum_kernel_ideal"] = acc(tuned_precomputed(), kid_tr, ytr, kid_te, yte)
    for use in ("raw", "mitigated"):
        mats, info = kernel_matrices(name, results, plan, use)
        out["models"][f"quantum_kernel_device_{use}"] = acc(
            tuned_precomputed(), mats["train"], ytr, mats["test"], yte
        )
        allk = np.concatenate([mats["train"][np.triu_indices(len(ytr))], mats["test"].ravel()])
        allid = np.concatenate([kid_tr[np.triu_indices(len(ytr))], kid_te.ravel()])
        slope, icpt = np.polyfit(allid, allk, 1)
        out[f"kernel_{use}"] = {
            "mean_abs_error": round(float(np.mean(np.abs(allk - allid))), 4),
            "max_abs_error": round(float(np.max(np.abs(allk - allid))), 4),
            "diag_mean": round(float(np.mean(np.diag(mats["train"]))), 4),
            "fit_slope": round(float(slope), 4),
            "fit_intercept": round(float(icpt), 4),
            "corr": round(float(np.corrcoef(allid, allk)[0, 1]), 4),
        }
        if use == "raw":
            out["jobs"] = info
            out["K_train_device"] = mats["train"].round(4).tolist()
            out["scatter"] = {"ideal": allid.round(4).tolist(), "device": allk.round(4).tolist()}
    out["K_train_ideal"] = kid_tr.round(4).tolist()
    # agreement between the device model and the ideal model, point by point
    a = np.array(out["models"]["quantum_kernel_device_raw"]["pred"])
    b = np.array(out["models"]["quantum_kernel_ideal"]["pred"])
    out["device_vs_ideal_same_prediction"] = int((a == b).sum())
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--results", default="results")
    a = ap.parse_args()
    results = HERE / a.results
    plan = json.loads((HERE / "plan.json").read_text())
    out = {"results_dir": a.results}
    if (results / "bell.json").exists():
        out["bell"] = analyze_bell(json.loads((results / "bell.json").read_text()))
    for name in plan["datasets"]:
        if (results / f"{name}_train.json").exists() and (results / f"{name}_test.json").exists():
            out[name] = analyze_dataset(name, results, plan)
    (results / "analysis.json").write_text(json.dumps(out))
    # short console report
    if "bell" in out:
        for tag in ("raw", "mitigated"):
            h = out["bell"][tag]["headline"]
            print(
                f"CHSH {tag}: S = {h['S']} +/- {h['S_err']}  ({h['sigma_above_2']} sigma above 2; ideal {out['bell']['ideal_S']})"
            )
    for name in plan["datasets"]:
        if name in out:
            print(name, {k: (v["accuracy"], v["ci95"]) for k, v in out[name]["models"].items()})
            print(
                "   kernel raw:",
                out[name]["kernel_raw"],
                "| same prediction as ideal:",
                out[name]["device_vs_ideal_same_prediction"],
                "/",
                out[name]["n_test"],
            )


if __name__ == "__main__":
    main()
