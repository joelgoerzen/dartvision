"""Accuracy benchmark of the detection pipeline under realistic disturbances (synthetic scenes).

    python tools/benchmark.py                 # all conditions
    python tools/benchmark.py verzeichnung    # selected conditions
    python tools/benchmark.py --rounds 20 --no-autocal --no-tracking
    python tools/benchmark.py schatten --record /tmp/bench   # + synthetic recording for tools/replay.py
"""

import argparse
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))

from app.bench import CONDITIONS, run  # noqa: E402


def measure(name: str, opts: dict) -> str:
    t0 = time.time()
    return f"{run(CONDITIONS[name], **opts).row()}   ({time.time() - t0:.0f} s)"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("conditions", nargs="*", help=f"one or more of: {', '.join(CONDITIONS)}")
    ap.add_argument("--rounds", type=int, default=12, help="3-dart rounds per condition")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--jobs", type=int, default=os.cpu_count() or 1, help="conditions measured at the same time")
    ap.add_argument("--no-autocal", action="store_true", help="only the clicked calibration points")
    ap.add_argument("--no-tracking", action="store_true", help="no drift tracking of the calibration")
    ap.add_argument("--record", type=Path, metavar="ORDNER",
                    help="also write a synthetic test recording (with truth) for tools/replay.py")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    names = a.conditions or list(CONDITIONS)
    recorder = None
    if a.record:
        from app import __version__
        from app.recorder import Recorder

        recorder = Recorder(a.record, f"{__version__} (benchmark)", min_free_bytes=0)
        recorder.start("Benchmark " + ", ".join(names), notes=f"seed {a.seed}, {a.rounds} Runden",
                       context={"simulation": True})
    opts = dict(rounds=a.rounds, seed=a.seed, autocal=not a.no_autocal, tracking=not a.no_tracking, verbose=a.verbose)
    if recorder is not None or a.jobs <= 1:
        for n in names:
            print(measure(n, {**opts, "recorder": recorder}), flush=True)
    else:
        with ProcessPoolExecutor(a.jobs) as pool:
            for row in pool.map(measure, names, [opts] * len(names)):
                print(row, flush=True)
    if recorder is not None:
        rid = recorder.stop("benchmark")
        recorder.flush()
        print(f"Aufnahme: {recorder.root / rid}")


if __name__ == "__main__":
    main()
