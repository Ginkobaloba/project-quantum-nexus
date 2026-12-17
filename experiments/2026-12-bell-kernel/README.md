# Bell test and quantum kernel classifier on IBM hardware (December 2026)

Two small experiments sized to fit inside the IBM Quantum Open Plan allowance
(10 minutes of machine time per rolling 28 days). Planned spend: about 5.5 minutes.

1. **Bell (CHSH) test.** Two entangled qubits, measured in four basis pairs while one
   measurement angle is swept. Any local hidden variable model keeps |S| at or below 2.
   Quantum mechanics allows up to 2.83. The raw, uncorrected S is the headline number.
2. **Quantum kernel classifier vs classical baselines.** A 2 qubit ZZ feature map
   kernel feeding an SVM, on two tiny datasets (20 train, 40 test each):
   - `adhoc` -- built from the feature map itself, so it is rigged in the quantum
     kernel's favor on purpose. It answers "does the hardware reproduce the kernel".
   - `moons` -- an ordinary classical toy set. It answers "does this help on normal data".
   Baselines: RBF SVM and logistic regression, plus the exact (noise free) quantum kernel.

What this is not: the Bell test is not loophole free (the qubits sit microns apart on
one chip), and nothing here is evidence of quantum advantage. Two qubits can be
simulated on a pocket calculator with a decent attention span.

## Files

| File | What it does |
| --- | --- |
| `plan.json` | The fixed plan: datasets, angles, shot counts. Seeded and written before any hardware time. |
| `make_plan.py` | Regenerates `plan.json` (needs scikit-learn). |
| `ibm_runner.py` | Hardware side. `check`, `run-all`, `summary`. Needs only qiskit, qiskit-ibm-runtime, numpy. |
| `ibm_runner_circuits.py` | Shared feature map helper used by the plan and the analysis. |
| `analysis.py` | Turns the result JSON into CHSH numbers, accuracies and kernel error stats. |
| `requirements-hardware.txt` | Pinned versions the runner was tested against. |
| `requirements-analysis.txt` | Extra packages for the plan, the simulation and the analysis. |

## Budget and safety rails

The runner submits five jobs, one at a time, in this order:

| Step | Executions | Estimated seconds |
| --- | --- | --- |
| `bell` | 104,000 | 38 |
| `adhoc_train` | 89,856 | 33 |
| `adhoc_test` | 316,416 | 113 |
| `moons_train` | 89,856 | 33 |
| `moons_test` | 316,416 | 113 |

Estimates use IBM's published rule of thumb (about 2 seconds per job plus 0.35 ms per
execution). The real rate is measured on the first job and later steps use it.

- Before each step the runner reads the remaining allowance and skips the step unless it
  fits with a 150 second reserve. A train step only runs if its test step also fits.
- Every job carries a hard `max_execution_time`, so IBM cancels it if it overruns.
- State is saved before and after every submission. Rerunning the same command resumes
  and never submits a step twice.
- The API token is never printed, logged or written to a result file.

## Runbook for the hardware run (Windows PC)

Do the steps in order. Stop at the first step that fails and say which one.

1. **Get the code without disturbing other work.** In the local clone of this repo run
   `git fetch origin`, then check this branch out in a separate worktree, for example
   `git worktree add ..\pqn-bell-kernel experiments/bell-kernel-2026-12`. Work only inside
   `experiments\2026-12-bell-kernel` of that worktree.
2. **Environment.** Create a venv inside the experiment folder (`python -m venv .venv`,
   already gitignored) and `pip install -r requirements-hardware.txt` into it. Do not
   change any existing environment.
3. **Credential.** Run `python ibm_runner.py check`. It lists saved Qiskit accounts with
   the token hidden, the remaining seconds, and the backends. It submits nothing.
   - If it reports no saved account and the main clone has a `.env` with
     `IBM_QUANTUM_API_KEY`, run the repo's own `scripts/setup_ibm_account.py` once from
     the main clone (using this venv plus `python-dotenv`), then run `check` again.
   - Never print, copy, move or commit the token or the `.env` file.
   - If there is no saved account and no `.env` key, stop. Drew has to add the key himself.
   - If `remaining_seconds` prints `None` or `check` errors, stop.
4. **Run.** From the experiment folder, as a background process with output going to
   `results\run.log`:
   `python ibm_runner.py run-all --out results --wait 21600`
   The queue can take minutes or hours. This uses no GPU and almost no CPU.
   - Exit code 0: all five steps done.
   - Exit code 3 (still queued) or 8 (IBM has not posted final usage yet): wait a few
     minutes and run the exact same command again. Repeat as needed.
   - Exit code 6: a step was skipped because it did not fit the budget. That is a
     normal, safe ending. Go to step 5.
   - Any other nonzero code: stop. Leave `results\state.json` alone. Resubmit nothing by
     hand.
5. **Wrap up.** Run `python ibm_runner.py summary --out results`. Commit the `results`
   folder (JSON files and `run.log` only, no `.venv`) to this same branch and push it.
   Do not merge anything.

## After the run (any machine)

```bash
pip install -r requirements-analysis.txt
python analysis.py --results results
```

writes `results/analysis.json` and prints the headline numbers.

## Local dress rehearsal (no account, no machine time)

```bash
python ibm_runner.py run-all --fake FakeTorino --out sim
python analysis.py --results sim
```
