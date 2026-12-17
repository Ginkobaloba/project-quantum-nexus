"""IBM Quantum runner: CHSH Bell test + 2-qubit quantum-kernel jobs.

Thin, budget-aware runner. It builds the circuits, submits them in job mode
with the Sampler primitive, and saves raw results as JSON. All statistics and
machine learning happen later in analysis.py, from those JSON files.

Usage:
  python ibm_runner.py check                 # account, usage, backends (no jobs)
  python ibm_runner.py run-all               # run every step, resumable
  python ibm_runner.py run-all --fake FakeTorino   # local noisy simulation, no account
  python ibm_runner.py summary               # print one compact JSON of all results

Safety rules built in:
  * Never prints or stores a token.
  * Before each job: estimates QPU seconds, reads the remaining allowance,
    and refuses to submit if the job would eat into the reserve.
  * One job per step, never resubmits a failed or cancelled job by itself.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from qiskit import QuantumCircuit
from qiskit.circuit import Parameter, ParameterVector
from qiskit.transpiler import generate_preset_pass_manager

HERE = Path(__file__).resolve().parent
PLAN = json.loads((HERE / "plan.json").read_text())
STEPS = ["bell", "adhoc_train", "adhoc_test", "moons_train", "moons_test"]


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(*a):
    print(f"[{now()}]", *a, flush=True)


# ---------------------------------------------------------------- circuits
def bell_circuit(basis: str) -> QuantumCircuit:
    """Bell pair, Ry(theta) on qubit 0, then measure qubit 0 / qubit 1 in Z or X.

    basis is two letters: first for qubit 0, second for qubit 1.
    """
    theta = Parameter("theta")
    qc = QuantumCircuit(2)
    qc.h(0)
    qc.cx(0, 1)
    qc.ry(theta, 0)
    for q, b in enumerate(basis):
        if b == "X":
            qc.h(q)
    qc.measure_all()
    return qc


CAL_STATES = ("00", "01", "10", "11")  # state[0] is qubit 0, state[1] is qubit 1


def cal_circuit() -> QuantumCircuit:
    """Prepare a basis state with Rx(0 or pi) on each qubit, then measure.

    Parameterised so one PUB can hold all four states, repeated as often as needed.
    """
    c = ParameterVector("c", 2)
    qc = QuantumCircuit(2)
    qc.rx(c[0], 0)
    qc.rx(c[1], 1)
    qc.measure_all()
    return qc


def cal_params(isa: QuantumCircuit, repeats: int) -> np.ndarray:
    rows = []
    for _ in range(repeats):
        for st in CAL_STATES:
            vals = {f"c[{q}]": (math.pi if ch == "1" else 0.0) for q, ch in enumerate(st)}
            rows.append([vals[p.name] for p in isa.parameters])
    return np.array(rows)


def feature_map(qc: QuantumCircuit, p, reps: int = 2) -> None:
    """ZZ feature map (Havlicek et al. 2019) on 2 qubits.

    p[0] = 2*x0, p[1] = 2*x1, p[2] = 2*(pi-x0)*(pi-x1), computed classically.
    """
    for _ in range(reps):
        qc.h(0)
        qc.h(1)
        qc.p(p[0], 0)
        qc.p(p[1], 1)
        qc.cx(0, 1)
        qc.p(p[2], 1)
        qc.cx(0, 1)


def kernel_circuit() -> QuantumCircuit:
    """U(x) then U(y)^dagger. The kernel value k(x, y) is P(measure 00)."""
    a = ParameterVector("a", 3)
    b = ParameterVector("b", 3)
    ux = QuantumCircuit(2)
    feature_map(ux, a)
    uy = QuantumCircuit(2)
    feature_map(uy, b)
    qc = ux.compose(uy.inverse())
    qc.measure_all()
    return qc


def angles(x) -> list[float]:
    x0, x1 = float(x[0]), float(x[1])
    return [2 * x0, 2 * x1, 2 * (math.pi - x0) * (math.pi - x1)]


def kernel_pairs(step: str):
    """Return (pairs, param_array) for a kernel step.

    train: all i <= j among train points (diagonal kept as a fidelity check).
    test:  every test point against every train point.
    """
    name, part = step.rsplit("_", 1)
    ds = PLAN["datasets"][name]
    xtr = ds["X_train"]
    if part == "train":
        pairs = [(i, j) for i in range(len(xtr)) for j in range(i, len(xtr))]
        rows = [(xtr[i], xtr[j]) for i, j in pairs]
    else:
        xte = ds["X_test"]
        pairs = [(i, j) for i in range(len(xte)) for j in range(len(xtr))]
        rows = [(xte[i], xtr[j]) for i, j in pairs]
    return pairs, rows


def bind_rows(isa: QuantumCircuit, rows) -> np.ndarray:
    """Parameter array in the transpiled circuit's own parameter order."""
    out = np.zeros((len(rows), len(isa.parameters)))
    for r, (x, y) in enumerate(rows):
        vals = {}
        for k, v in enumerate(angles(x)):
            vals[f"a[{k}]"] = v
        for k, v in enumerate(angles(y)):
            vals[f"b[{k}]"] = v
        out[r] = [vals[p.name] for p in isa.parameters]
    return out


# ---------------------------------------------------------------- backend
def get_backend(args):
    if args.fake:
        from qiskit_ibm_runtime import fake_provider

        return None, getattr(fake_provider, args.fake)()
    from qiskit_ibm_runtime import QiskitRuntimeService

    service = QiskitRuntimeService(name=args.account) if args.account else QiskitRuntimeService()
    state = load_state(args)
    if state.get("backend"):
        return service, service.backend(state["backend"])
    if args.backend:
        return service, service.backend(args.backend)
    return service, service.least_busy(operational=True, simulator=False, min_num_qubits=2)


def remaining_seconds(service) -> float | None:
    if service is None:
        return None
    try:
        u = service.usage()
    except Exception as e:  # noqa: BLE001
        log("usage() failed:", type(e).__name__, e)
        return None
    for k in ("usage_remaining_seconds",):
        if u.get(k) is not None:
            return float(u[k])
    return None


def state_path(args) -> Path:
    return Path(args.out) / "state.json"


def load_state(args) -> dict:
    p = state_path(args)
    return json.loads(p.read_text()) if p.exists() else {"jobs": {}}


def write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def save_state(args, state) -> None:
    Path(args.out).mkdir(parents=True, exist_ok=True)
    write_atomic(state_path(args), json.dumps(state, indent=1))


def step_executions(step: str) -> int:
    """Executions of a step straight from the plan (no transpile needed)."""
    if step == "bell":
        b = PLAN["bell"]
        return (4 * b["cal_repeats"] + 4 * (len(b["sweep_thetas"]) + b["headline_repeats"])) * b[
            "shots"
        ]
    pairs, _ = kernel_pairs(step)
    return (4 * PLAN["kernel_cal_repeats"] + len(pairs)) * PLAN["kernel_shots"]


def effective_remaining(service, state) -> float | None:
    """API figure, never more than our own ledger (API usage can lag behind finished jobs)."""
    rem = remaining_seconds(service)
    if rem is None:
        return None
    state.setdefault("ledger_start", rem)
    spent = sum(float(j.get("usage_seconds") or 0.0) for j in state["jobs"].values())
    return min(rem, float(state["ledger_start"]) - spent)


def pick_layout(backend, state) -> list[int]:
    """Let the transpiler choose the best pair once, then pin it for every circuit."""
    if state.get("layout"):
        return state["layout"]
    pm = generate_preset_pass_manager(optimization_level=3, backend=backend, seed_transpiler=7)
    isa = pm.run(kernel_circuit())
    layout = isa.layout.initial_index_layout(filter_ancillas=True)
    state["layout"] = [int(q) for q in layout]
    return state["layout"]


def qubit_report(backend, layout) -> dict:
    rep = {"layout": layout}
    try:
        t = backend.target
        for q in layout:
            qp = t.qubit_properties[q]
            rep[f"q{q}"] = {
                "t1_us": None if qp.t1 is None else round(qp.t1 * 1e6, 1),
                "t2_us": None if qp.t2 is None else round(qp.t2 * 1e6, 1),
                "readout_error": getattr(t["measure"][(q,)], "error", None),
            }
        for g in ("cz", "ecr", "cx", "rzz"):
            if g in t.operation_names:
                for pair in (tuple(layout), tuple(reversed(layout))):
                    if pair in t[g] and t[g][pair] is not None:
                        rep[f"{g}{list(pair)}"] = {
                            "error": t[g][pair].error,
                            "duration_ns": (
                                None
                                if t[g][pair].duration is None
                                else round(t[g][pair].duration * 1e9, 1)
                            ),
                        }
    except Exception as e:  # noqa: BLE001
        rep["note"] = f"properties unavailable: {type(e).__name__}"
    return rep


# ---------------------------------------------------------------- steps
def build_pubs(step: str, backend, layout):
    pm = generate_preset_pass_manager(
        optimization_level=3, backend=backend, initial_layout=layout, seed_transpiler=7
    )
    meta = {"pubs": []}
    pubs = []
    # The current Sampler needs one shot count for the whole job, so higher-precision
    # points are done by repeating a parameter set rather than by raising shots.
    if step == "bell":
        b = PLAN["bell"]
        shots = b["shots"]
        thetas = list(b["sweep_thetas"]) + list(
            b["headline_theta"] for _ in range(b["headline_repeats"])
        )
        isa_cal = pm.run(cal_circuit())
        pubs.append((isa_cal, cal_params(isa_cal, b["cal_repeats"]), shots))
        meta["pubs"].append({"kind": "cal", "n": 4 * b["cal_repeats"], "shots": shots})
        for basis in ("ZZ", "ZX", "XZ", "XX"):
            isa = pm.run(bell_circuit(basis))
            pubs.append((isa, np.array(thetas)[:, None], shots))
            meta["pubs"].append({"kind": "bell", "basis": basis, "n": len(thetas), "shots": shots})
        meta["thetas"] = thetas
        meta["n_sweep"] = len(b["sweep_thetas"])
    else:
        pairs, rows = kernel_pairs(step)
        isa = pm.run(kernel_circuit())
        shots = PLAN["kernel_shots"]
        isa_cal = pm.run(cal_circuit())
        pubs.append((isa_cal, cal_params(isa_cal, PLAN["kernel_cal_repeats"]), shots))
        meta["pubs"].append({"kind": "cal", "n": 4 * PLAN["kernel_cal_repeats"], "shots": shots})
        chunk = PLAN.get("kernel_chunk", 250)
        params = bind_rows(isa, rows)
        for c in range(0, len(rows), chunk):
            pubs.append((isa, params[c : c + chunk], shots))
            meta["pubs"].append(
                {"kind": "kernel", "start": c, "n": len(rows[c : c + chunk]), "shots": shots}
            )
        meta["pairs"] = pairs
        meta["kernel_depth"] = isa.depth()
        meta["kernel_ops"] = {k: int(v) for k, v in isa.count_ops().items()}
    meta["executions"] = int(sum(p["n"] * p["shots"] for p in meta["pubs"]))
    # sanity: every circuit sits on the pinned pair
    for circ, _, _ in pubs:
        used = sorted(
            {
                circ.find_bit(q).index
                for inst in circ.data
                if inst.operation.name == "measure"
                for q in inst.qubits
            }
        )
        assert used == sorted(layout), (used, layout)
    return pubs, meta


def estimate_seconds(executions: int, scale: float = 1.0) -> float:
    # IBM's quick formula: 2 s per sub-job + 0.00035 s per execution.
    return (2.0 + 0.00035 * executions) * scale


def probs_from_bitarray(ba, n: int) -> list[list[float]]:
    """Per parameter set: probabilities of outcomes 00, 01, 10, 11 (qubit1 qubit0 as bits c1 c0)."""
    arr = np.asarray(ba.array)  # (..., shots, 1) uint8, bit0 = clbit 0
    arr = arr.reshape(n, -1)
    out = []
    for row in arr:
        c = np.bincount(row & 3, minlength=4).astype(float)
        out.append((c / c.sum()).tolist())
    return out


def collect(step: str, job, meta: dict, args, extra: dict) -> None:
    res = job.result()
    data = {"step": step, "collected_at": now(), **extra, "cal": {}, "bell": {}, "kernel_p": []}
    for i, pm_ in enumerate(meta["pubs"]):
        ba = res[i].data.meas
        p = np.array(probs_from_bitarray(ba, pm_["n"]))
        if pm_["kind"] == "cal":
            # average the repeats; rows cycle through CAL_STATES
            for k, st in enumerate(CAL_STATES):
                data["cal"][st] = [round(float(v), 5) for v in p[k::4].mean(axis=0)]
            data["cal_shots_per_state"] = pm_["shots"] * pm_["n"] // 4
        elif pm_["kind"] == "bell":
            data["bell"][pm_["basis"]] = [[round(float(v), 5) for v in row] for row in p]
        else:
            data["kernel_p"].extend([[round(float(v), 5) for v in row] for row in p])
    for k in ("thetas", "n_sweep"):
        if k in meta:
            data[k] = meta[k]
    data["shots"] = meta["pubs"][0]["shots"]
    if "pairs" in meta:
        data["pairs"] = meta["pairs"]
    data["meta"] = {k: v for k, v in meta.items() if k != "pairs"}
    try:
        data["usage_seconds"] = job.usage()
    except Exception as e:  # noqa: BLE001
        data["usage_seconds"] = None
        data["usage_note"] = f"{type(e).__name__}"
    try:
        m = job.metrics()
        data["metrics"] = {k: m.get(k) for k in ("usage", "timestamps", "qiskit_version") if k in m}
    except Exception:  # noqa: BLE001
        pass
    Path(args.out).mkdir(parents=True, exist_ok=True)
    (Path(args.out) / f"{step}.json").write_text(json.dumps(data))
    log(f"{step}: saved results, usage_seconds={data.get('usage_seconds')}")


def run_all(args) -> int:
    prev = load_state(args).get("backend")
    if prev and prev.startswith("fake_") != bool(args.fake):
        log(
            f"{args.out} already holds results for backend {prev}. Use a different --out. Nothing was submitted."
        )
        return 2
    service, backend = get_backend(args)
    state = load_state(args)
    state.setdefault("jobs", {})
    if state.get("backend") and state["backend"] != backend.name:
        log(
            f"{args.out} belongs to backend {state['backend']}, not {backend.name}. Use a different --out."
        )
        return 2
    state["backend"] = backend.name
    layout = pick_layout(backend, state)
    state["qubits"] = qubit_report(backend, layout)
    save_state(args, state)
    log(f"backend={backend.name} layout={layout}")
    from qiskit_ibm_runtime import SamplerV2

    bad = [s for s in (args.only or []) if s not in STEPS]
    if bad:
        log(f"Unknown step(s) {bad}. Valid: {STEPS}. Nothing was submitted.")
        return 2
    steps = [s for s in STEPS if (not args.only or s in args.only)]
    for step in steps:
        out_file = Path(args.out) / f"{step}.json"
        if out_file.exists():
            js0 = state["jobs"].get(step) or {}
            if service is not None and js0.get("job_id") and js0.get("final") != "done":
                rc = finalize_usage(args, state, step, service.job(js0["job_id"]))
                if rc:
                    return rc
            log(f"{step}: already collected, skipping")
            continue
        pubs, meta = build_pubs(step, backend, layout)
        js = state["jobs"].get(step)
        job = None
        if js and js.get("job_id") and service is not None:
            job = service.job(js["job_id"])
            log(f"{step}: found existing job {js['job_id']}")
        elif js and js.get("final") in ("failed", "skipped_budget"):
            log(f"{step}: earlier attempt ended as {js['final']}; not resubmitting. Stop.")
            return 4
        elif js and js.get("submitting") and service is not None:
            found = service.jobs(job_tags=[js["nonce"]], limit=5)
            if len(found) == 1:
                job = found[0]
                js["job_id"] = job.job_id()
                js.pop("submitting", None)
                save_state(args, state)
                log(f"{step}: adopted job {js['job_id']} from an interrupted submission")
            else:
                log(
                    f"{step}: a submission was started at {js.get('marked_at')} but {len(found)} jobs carry tag {js['nonce']}. "
                    "Check the IBM dashboard. If no job exists, remove this step from state.json and run again. Stop."
                )
                return 7
        if job is None:
            scale = float(state.get("usage_scale", 1.0))
            est = estimate_seconds(meta["executions"], scale)
            rem = effective_remaining(service, state)
            need = est
            if step.endswith("_train"):
                partner = step[: -len("train")] + "test"
                if (
                    partner in steps
                    and not (Path(args.out) / f"{partner}.json").exists()
                    and not (state["jobs"].get(partner) or {}).get("job_id")
                ):
                    need = est + estimate_seconds(step_executions(partner), scale)
            log(
                f"{step}: executions={meta['executions']} estimate={est:.1f}s need={need:.1f}s remaining={rem}"
            )
            if service is not None:
                if rem is None:
                    log("Cannot read remaining allowance. Stopping rather than guessing.")
                    return 5
                if need > rem - args.reserve:
                    log(
                        f"{step}: SKIPPED for budget (needs {need:.1f}s incl. its test job, remaining {rem:.1f}s, reserve {args.reserve}s)"
                    )
                    state["jobs"][step] = {
                        "final": "skipped_budget",
                        "estimate": est,
                        "remaining": rem,
                    }
                    save_state(args, state)
                    return 6
            sampler = SamplerV2(mode=backend)
            if service is not None:
                sampler.options.dynamical_decoupling.enable = False
                sampler.options.twirling.enable_gates = False
                sampler.options.twirling.enable_measure = False
                # the first job runs on the unverified formula, so give it more headroom before IBM would cancel it
                mult = 2.5 if state.get("usage_scale") else 4.0
                sampler.options.max_execution_time = max(args.min_cap, int(math.ceil(est * mult)))
            nonce = f"run-{uuid.uuid4().hex[:12]}"
            if service is not None:
                sampler.options.environment.job_tags = ["paradigm-portfolio", step, nonce]
                state["jobs"][step] = {
                    "submitting": True,
                    "nonce": nonce,
                    "marked_at": now(),
                    "estimate": est,
                    "executions": meta["executions"],
                }
                save_state(args, state)
            job = sampler.run(pubs)
            jid = job.job_id()
            log(f"{step}: submitted job {jid}")
            state["jobs"][step] = {
                "job_id": jid,
                "submitted_at": now(),
                "estimate": est,
                "executions": meta["executions"],
                "nonce": nonce,
            }
            save_state(args, state)
        # wait
        t0 = time.time()
        while True:
            status = job.status()
            status = status if isinstance(status, str) else getattr(status, "name", str(status))
            if status in ("DONE", "ERROR", "CANCELLED"):
                break
            if time.time() - t0 > args.wait:
                log(
                    f"{step}: still {status} after {args.wait}s. Run the same command again later to resume."
                )
                return 3
            time.sleep(args.poll)
        if status != "DONE":
            msg = ""
            try:
                msg = job.error_message() or ""
            except Exception:  # noqa: BLE001
                pass
            log(f"{step}: job ended {status}. {msg[:400]}")
            state["jobs"][step]["final"] = "failed"
            state["jobs"][step]["status"] = status
            state["jobs"][step]["error"] = msg[:400]
            save_state(args, state)
            return 4
        collect(
            step,
            job,
            meta,
            args,
            {
                "backend": backend.name,
                "job_id": job.job_id(),
                "qubits": state["qubits"],
                "submitted_at": state["jobs"][step].get("submitted_at"),
            },
        )
        if service is not None:
            rc = finalize_usage(args, state, step, job)
            if rc:
                return rc
    rem = remaining_seconds(service)
    log(f"ALL DONE. remaining_seconds={rem}")
    return 0


def finalize_usage(args, state, step: str, job) -> int:
    """Record the job's final QPU seconds. Returns 0, or 8 if IBM has not finalised it yet."""
    used = None
    for _ in range(60):
        try:
            used = job.usage()
        except Exception:  # noqa: BLE001
            used = None
        if used:
            break
        time.sleep(5)
    if not used:
        log(
            f"{step}: results are saved but IBM has not reported final usage yet. Run the same command again in a few minutes."
        )
        return 8
    js = state["jobs"][step]
    js["usage_seconds"] = used
    formula = estimate_seconds(js.get("executions") or step_executions(step), 1.0)
    state["usage_scale"] = max(1.0, float(state.get("usage_scale", 1.0)), used / formula)
    log(
        f"{step}: actual {used:.1f}s vs formula {formula:.1f}s, scale now {state['usage_scale']:.2f}"
    )
    js["final"] = "done"
    save_state(args, state)
    p = Path(args.out) / f"{step}.json"
    d = json.loads(p.read_text())
    d["usage_seconds"] = used
    write_atomic(p, json.dumps(d))
    return 0


def check(args) -> int:
    from qiskit_ibm_runtime import QiskitRuntimeService

    saved = QiskitRuntimeService.saved_accounts()
    safe = {
        n: {
            k: ("<hidden>" if k == "token" else ("<set>" if k == "instance" and v else v))
            for k, v in a.items()
        }
        for n, a in saved.items()
    }
    print("saved accounts:", json.dumps(safe, indent=1))
    service = QiskitRuntimeService(name=args.account) if args.account else QiskitRuntimeService()
    u = service.usage()
    print(
        "usage:",
        json.dumps(
            {k: v for k, v in u.items() if "crn" not in k.lower() and "instance" not in k.lower()},
            indent=1,
            default=str,
        ),
    )
    import qiskit
    import qiskit_ibm_runtime

    print(
        "versions: python",
        sys.version.split()[0],
        "qiskit",
        qiskit.__version__,
        "qiskit-ibm-runtime",
        qiskit_ibm_runtime.__version__,
    )
    print("remaining_seconds:", remaining_seconds(service))
    print(
        "planned seconds (formula):",
        {st: round(estimate_seconds(step_executions(st)), 1) for st in STEPS},
    )
    for b in service.backends(simulator=False, operational=True):
        try:
            st = b.status()
            print(
                f"backend {b.name}: qubits={b.num_qubits} pending_jobs={st.pending_jobs} rep_delay={getattr(b, 'default_rep_delay', None)}"
            )
        except Exception as e:  # noqa: BLE001
            print(f"backend {b.name}: status unavailable ({type(e).__name__})")
    return 0


def summary(args) -> int:
    out = {}
    for step in STEPS:
        p = Path(args.out) / f"{step}.json"
        if p.exists():
            d = json.loads(p.read_text())
            d.pop("pairs", None)
            if d.get("kernel_p"):
                d["p00"] = [round(r[0], 4) for r in d.pop("kernel_p")]
            else:
                d.pop("kernel_p", None)
            out[step] = d
    sp = state_path(args)
    if sp.exists():
        out["state"] = json.loads(sp.read_text())
    (Path(args.out) / "all_results.json").write_text(json.dumps(out, separators=(",", ":")))
    print(json.dumps(out, separators=(",", ":")))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["check", "run-all", "summary"])
    ap.add_argument("--fake", default=None, help="fake backend class name for local simulation")
    ap.add_argument("--backend", default=None)
    ap.add_argument("--account", default=None, help="saved account name, if not the default")
    ap.add_argument("--out", default=str(HERE / "results"))
    ap.add_argument("--only", nargs="*", default=None)
    ap.add_argument(
        "--reserve", type=float, default=150.0, help="seconds of allowance to leave untouched"
    )
    ap.add_argument(
        "--wait", type=float, default=1500.0, help="max seconds to wait per step before exiting"
    )
    ap.add_argument("--poll", type=float, default=20.0)
    ap.add_argument(
        "--min-cap", type=int, default=60, help="smallest per-job QPU time cap in seconds"
    )
    args = ap.parse_args()
    return {"check": check, "run-all": run_all, "summary": summary}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
