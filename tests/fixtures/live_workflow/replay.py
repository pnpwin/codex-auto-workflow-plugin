import random
import sys

from ranking import rank


def run(seed):
    rows = [("a", 9), ("b", 9), ("c", 2), ("d", 3)]
    random.Random(seed).shuffle(rows)
    expected = [("a", 9), ("b", 9), ("d", 3), ("c", 2)]
    if rank(rows) != expected:
        raise SystemExit("replay failed for seed " + str(seed))


if __name__ == "__main__":
    if sys.argv[1:] == ["--all"]:
        for seed in range(30):
            run(seed)
        print("PASS: 30/30 replay seeds")
    else:
        run(int(sys.argv[1]))
