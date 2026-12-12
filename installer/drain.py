"""Pause admission and wait inside the installed supervisor before stopping workers."""

import time

from forgeflow.local_workbench.runtime import main


def drain():
    # Run the installed image's own admission and idle checks, including on upgrades.
    if main(["quiesce"]) != 0:
        return 1
    for _ in range(150):
        if main(["doctor", "--require-idle"]) == 0:
            return 0
        time.sleep(2)
    raise SystemExit("Background work is still active or could not be verified. "
                     "Admission remains paused. Retry after it finishes.")


if __name__ == "__main__":
    raise SystemExit(drain())
