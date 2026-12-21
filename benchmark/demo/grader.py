"""Grade the synthetic counter artifact independently of the adapter."""

import json
from pathlib import Path
import sys


def main():
    assert json.load(sys.stdin) == {"fixture": "counter"}
    accepted = Path("counter.txt").read_bytes() == b"1\n"
    print(json.dumps({"accepted": accepted, "defects": int(not accepted)}))


if __name__ == "__main__":
    main()
