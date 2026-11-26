#!/usr/bin/env python3
"""
Quantum simulator hardware sizer.

Inputs : program type, number of qubits (1-200), concurrent users (1-20)
Outputs: recommended GPU, RAM, CPU and STORAGE

Usage:
    python quantum-hardware-sizer.py                       # interactive prompts
    python quantum-hardware-sizer.py -p qml -q 25 -u 5     # non-interactive

IMPORTANT: this is a rule-of-thumb sizing model, not a benchmark. Numbers are
approximate and assume all users are active at the same time (worst case).
Validate against a real benchmark and current vendor specs before buying.

Amitava Chakraborty 16/03/2026
IBM


Sample outputs:
QML, 25 qubits, 5 users: RTX 5090, 64 GB RAM, 24 cores, 512 GB NVMe.
Small experiments, 12 qubits, 20 users: no GPU, 64 GB RAM, 24 cores, 512 GB NVMe.
QNN, 150 qubits, 10 users: no GPU, 128 GB RAM, 96 cores, 2 TB NVMe.
QNN, 30 qubits, 20 users: 2× B200, 192 GB RAM, 128 cores, 2 TB NVMe.

Details: How it decides:

* Up to 32 qubits it sizes an exact statevector. 
* Above 32 it switches to MPS (approximate, CPU-bound), so no GPU is recommended.
* From 27 qubits it limits heavy jobs to 2 at a time through a queue.
* It assumes all users are active at once, which is the worst case.
* GPU choice depends on both memory and bandwidth.

Caveat: this is a rule-of-thumb model, 
and the constants are tunable at the top of the file. 
The bandwidth heuristic is calibrated to my earlier estimates, 
not to real benchmarks. 
Run a benchmark on your own hardware and check current vendor specs 
before using the output in a purchase.
"""
import argparse
import math
import sys

# ----------------------------------------------------------------- limits ---
GIB = 2 ** 30
MAX_QUBITS = 200
MAX_USERS = 20
MAX_EXACT_QUBITS = 32      # exact statevector beyond this is impractical
QUEUE_THRESHOLD = 27       # jobs at/above this qubit count run through a queue
QUEUE_SLOTS = 2            # concurrent heavy jobs allowed
OS_RESERVE_GB = 16         # OS + JupyterHub
HEADROOM = 1.15            # 15% safety margin on RAM
BW_PER_UNIT_GBS = 150      # heuristic: GB/s of GPU bandwidth per "work unit"

# ------------------------------------------------------- workload profiles ---
# bytes      : bytes per amplitude (8 = single precision, 16 = double)
# mem_mult   : working-memory multiplier on the state (gradients, temporaries)
# overhead   : per-user Python/Jupyter/framework RAM in GB
# cpu        : CPU cores per user (statevector) / mps_cpu (MPS)
# bw_weight  : relative GPU bandwidth load per circuit evaluation
# home/shared: storage per user / shared datasets in GB
# chi        : MPS bond dimension used for sizing
# gpu_min_q  : qubit count from which a GPU is recommended
PROFILES = {
    "small": dict(label="Small-scale experiments", bytes=16, mem_mult=2,
                  overhead=1.5, cpu=1, mps_cpu=2, bw_weight=0.2,
                  home=5, shared=10, chi=64, gpu_min_q=26),
    "non_ml": dict(label="Non-ML algorithms (Grover, QFT, QPE, VQE)", bytes=16,
                   mem_mult=2, overhead=2.0, cpu=2, mps_cpu=4, bw_weight=0.5,
                   home=10, shared=50, chi=64, gpu_min_q=26),
    "qml": dict(label="QML (variational circuits, quantum kernels)", bytes=8,
                mem_mult=3, overhead=3.0, cpu=4, mps_cpu=8, bw_weight=1.0,
                home=20, shared=100, chi=128, gpu_min_q=20),
    "qnn": dict(label="QNN (hybrid PyTorch + quantum layers)", bytes=8,
                mem_mult=4, overhead=5.0, cpu=6, mps_cpu=8, bw_weight=1.5,
                home=50, shared=300, chi=128, gpu_min_q=20),
}

# name, memory GB, bandwidth GB/s (approximate; verify current specs)
# keep it updated
GPUS = [
    ("NVIDIA GB10 / DGX Spark class (128 GB unified)", 128, 270),
    ("NVIDIA RTX 5090 (32 GB)", 32, 1790),
    ("NVIDIA RTX PRO 6000 Blackwell (96 GB)", 96, 1790),
    ("NVIDIA H100 (80 GB)", 80, 3350),
    ("NVIDIA H200 (141 GB)", 141, 4800),
    ("NVIDIA B200 (192 GB)", 192, 8000),
]

RAM_TIERS = [16, 32, 64, 128, 192, 256, 384, 512, 768, 1024, 1536, 2048, 3072, 4096]
CPU_TIERS = [8, 16, 24, 32, 48, 64, 96, 128, 192]
STORAGE_TIERS = [512, 1000, 2000, 4000, 8000, 16000]


def round_up(value, tiers):
    for t in tiers:
        if value <= t:
            return t
    return math.ceil(value / tiers[-1]) * tiers[-1]


def fmt_gb(gb):
    return f"{gb / 1000:.1f} TB" if gb >= 1000 else f"{gb:.0f} GB"


def fmt_ram(gb):
    return f"{gb / 1024:.1f} TB" if gb >= 1024 else f"{gb:.0f} GB"


# ------------------------------------------------------------------- model ---
def plan(program, n, users):
    p = PROFILES[program]
    exact = n <= MAX_EXACT_QUBITS
    notes = []

    if exact:
        method = "Statevector (exact)"
        state_gb = p["bytes"] * 2 ** n / GIB
        active = users if n < QUEUE_THRESHOLD else min(users, QUEUE_SLOTS)
        use_gpu = n >= p["gpu_min_q"]
    else:
        method = f"Matrix Product State (approximate, bond dimension {p['chi']})"
        state_gb = n * p["chi"] ** 2 * 16 * 8 / GIB   # x8 workspace factor
        active = users
        use_gpu = False

    # ---- RAM
    if exact and use_gpu:
        state_ram = active * state_gb                 # host staging copy only
    elif exact:
        state_ram = active * state_gb * p["mem_mult"]
    else:
        state_ram = active * state_gb
    ram_need = (users * p["overhead"] + state_ram + OS_RESERVE_GB) * HEADROOM
    ram = round_up(ram_need, RAM_TIERS)

    # ---- GPU
    if use_gpu:
        mem_need = active * (state_gb * p["mem_mult"] + 1)
        bw_need = active * 2 ** (n - 25) * p["bw_weight"] * BW_PER_UNIT_GBS
        for name, mem, bw in GPUS:
            if mem_need <= 0.9 * mem and bw_need <= bw:
                gpu = name
                break
        else:
            name, mem, bw = GPUS[-1]
            count = max(math.ceil(mem_need / (0.9 * mem)), math.ceil(bw_need / bw))
            gpu = f"{count} x {name}"
            notes.append("Load exceeds one GPU: consider fewer concurrent jobs, "
                         "a lower qubit count, or cloud GPUs for peak demand.")
    elif exact:
        gpu = "Not required (CPU-only is fine at this size)"
        if program == "qnn":
            gpu = "Optional: any 8-16 GB CUDA GPU for the PyTorch layers"
    else:
        gpu = "Not useful (MPS is CPU-bound)"

    # ---- CPU
    per_user = p["cpu"] if exact else p["mps_cpu"]
    cpu = round_up(users * per_user + 4, CPU_TIERS)

    # ---- Storage
    storage_need = (100 + users * p["home"] + p["shared"]) * 1.3
    storage = round_up(storage_need, STORAGE_TIERS)

    # ---- Notes
    if not exact:
        notes.append(f"Above {MAX_EXACT_QUBITS} qubits exact simulation is not possible. "
                     "MPS only works for low-entanglement circuits (shallow depth, "
                     "linear entanglement). Clifford-only circuits can use the "
                     "stabilizer method instead.")
    if exact and n >= QUEUE_THRESHOLD:
        notes.append(f"At {n} qubits, run at most {QUEUE_SLOTS} jobs at a time "
                     "through a queue; other users wait.")
    if program in ("qml", "qnn") and exact and n >= 20:
        notes.append("Use adjoint differentiation and single precision. Avoid "
                     "backprop and parameter-shift on large statevectors.")
    if exact and use_gpu:
        notes.append("Software: PennyLane Lightning-GPU or CUDA-Q "
                     "(check ARM64/Blackwell support if using GB10).")
    if users > 10:
        notes.append("Use JupyterHub with per-user cgroup limits and a job scheduler.")

    return dict(label=p["label"], method=method, gpu=gpu, ram=ram,
                cpu=cpu, storage=storage, state_gb=state_gb, active=active,
                notes=notes)


# --------------------------------------------------------------------- CLI ---
def ask_int(prompt, lo, hi):
    while True:
        raw = input(f"{prompt} [{lo}-{hi}]: ").strip()
        try:
            val = int(raw)
            if lo <= val <= hi:
                return val
        except ValueError:
            pass
        print(f"  Please enter a whole number from {lo} to {hi}.")


def ask_program():
    keys = list(PROFILES)
    print("Type of program:")
    for i, k in enumerate(keys, 1):
        print(f"  {i}. {k:7s} - {PROFILES[k]['label']}")
    while True:
        raw = input("Choose 1-4 or name: ").strip().lower().replace("-", "_")
        if raw.isdigit() and 1 <= int(raw) <= len(keys):
            return keys[int(raw) - 1]
        if raw in PROFILES:
            return raw
        print("  Invalid choice.")


def main():
    ap = argparse.ArgumentParser(description="Quantum simulator hardware sizer")
    ap.add_argument("-p", "--program", choices=list(PROFILES))
    ap.add_argument("-q", "--qubits", type=int)
    ap.add_argument("-u", "--users", type=int)
    a = ap.parse_args()

    program = a.program or ask_program()
    qubits = a.qubits if a.qubits is not None else ask_int("Number of qubits", 1, MAX_QUBITS)
    users = a.users if a.users is not None else ask_int("Concurrent users", 1, MAX_USERS)

    if not (1 <= qubits <= MAX_QUBITS) or not (1 <= users <= MAX_USERS):
        sys.exit(f"Qubits must be 1-{MAX_QUBITS} and users 1-{MAX_USERS}.")

    r = plan(program, qubits, users)
    print("\n=== Recommended hardware ===")
    print(f"Workload : {r['label']}")
    print(f"Qubits   : {qubits}   Users: {users}")
    print(f"Method   : {r['method']}")
    print("-" * 40)
    print(f"GPU      : {r['gpu']}")
    print(f"RAM      : {fmt_ram(r['ram'])}")
    print(f"CPU      : {r['cpu']} cores")
    print(f"STORAGE  : {fmt_gb(r['storage'])} NVMe")
    print("-" * 40)
    print(f"State size per job: {r['state_gb']:.2f} GB | "
          f"concurrent heavy jobs: {r['active']}")
    if r["notes"]:
        print("\nNotes:")
        for n_ in r["notes"]:
            print(f"  - {n_}")
    print("\nRough estimate only. Benchmark and verify vendor specs before buying.")


if __name__ == "__main__":
    main()