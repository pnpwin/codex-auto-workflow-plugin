"""Concurrent packaged hook processes. Only synthetic payloads and disposable fixtures.

Run with Python 3.10+ from the repository root, after building the marketplace.
This script never invokes a push or reads a configured Codex profile.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
import hashlib
import itertools
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time

PACKAGE = Path(__file__).resolve().parents[1] / "plugins/auto-workflow-checks"
HOOK = PACKAGE / "hooks/checks.py"
DOCUMENT = "identical result\n"
PROMPT = "same task"
PUSH = "git push origin HEAD"


def sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


def encode(v):
    return json.dumps(v, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class Case:
    label: str
    cwd: Path
    tree: str
    number: int
    target: str = ""

    @property
    def session(self):
        return "matrix-" + self.label

    @property
    def task(self):
        return sha(encode([sha(str(self.cwd)), sha(self.session), sha("root-turn")]))

    def event(self, kind, **kw):
        return dict(session_id=self.session, turn_id="root-turn", hook_event_name=kind,
                    cwd=str(self.cwd), permission_mode="default") | kw

    def actor(self, name):
        return self.label + "-" + name

    def spawn(self, name, role):
        return dict(tool_name="collaborationspawn_agent", tool_use_id="call-" + name,
                    tool_input=dict(message=PROMPT, agent_type=f"awc_{role}", task_name=name))

    def child(self, name, role=None):
        return dict(agent_id=self.actor(name), agent_type=f"awc_{role or name}",
                    turn_id="turn-" + name)


def setup(base):
    home = base / "home"
    home.mkdir()
    data = home / ".codex/plugins/data/auto-workflow-checks-auto-workflow-local"
    data.mkdir(parents=True, mode=0o700)
    env = dict(PATH=os.pathsep.join([str(Path(sys.executable).parent), "/usr/bin", "/bin"]),
               HOME=str(home), CODEX_HOME=str(home / ".codex"), PLUGIN_DATA=str(data),
               PLUGIN_ROOT=str(PACKAGE), TMPDIR=str(base), GIT_CONFIG_GLOBAL=os.devnull,
               GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    trees = {}
    cases = []

    def git(root, *args):
        subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "-c", "commit.gpgSign=false", "-c", "core.hooksPath=/dev/null", *args],
                       cwd=root, env=env, capture_output=True, check=True, timeout=15)

    def case(name, root, tree="", target=""):
        cases.append(Case(name, root, tree, len(cases) + 1, target))

    for tree in ("P", "Q"):
        root = trees[tree] = home / tree
        root.mkdir()
        git(root, "init", "-q", "--template=")
        git(root, "remote", "add", "origin", str(base / (tree + ".git")))
        for child in ("a", "b"):
            (root / child).mkdir()
            (root / child / "result.txt").write_text(DOCUMENT)
        (root / "artifact.py").write_text("value = 1\n")
        git(root, "add", ".")
        git(root, "commit", "-qm", "identical fixture")
    trees["W"] = home / "worktree"
    git(trees["P"], "worktree", "add", "-b", "fixture-linked", "-q", str(trees["W"]), "HEAD")
    case("P1", trees["P"], "P")
    case("P2", trees["P"], "P")
    case("Pa", trees["P"] / "a", "P")
    case("Pb", trees["P"] / "b", "P")
    case("W", trees["W"], "W")
    case("Q", trees["Q"], "Q")
    for label, root, target in [
        ("H1", home, "report.md"), ("H2", home, "report.md"), ("H3", home, "other.md"),
        ("X1", base / "outside", "report.md"), ("X2", base / "outside", "report.md"),
        ("Y", base / "elsewhere", "report.md"),
    ]:
        root.mkdir(exist_ok=True)
        (root / target).write_text(DOCUMENT)
        assert not (root / ".git").exists() and not (root / ".agents").exists()
        case(label, root, target=target)
    # This file must never be enumerated or inspected by a document hook.
    (home / "unrelated-private.marker").write_text("unrelated fixture")
    return cases, trees, data, env


# Run the actual isolated entry point, adding only an observation guard to the
# non-project cases. A scan, unrelated file read or subprocess fails the test.
AUDIT = r"""
import os, sys, runpy
root = os.getcwd()
target = os.path.join(root, sys.argv[2])
data = os.environ["PLUGIN_DATA"]
def guard(event, args):
    if event == "subprocess.Popen":
        os._exit(91)
    if event in ("os.scandir", "os.listdir", "open") and args and isinstance(args[0], (str, bytes)):
        path = os.path.abspath(os.fsdecode(args[0]))
        if path == root or (path.startswith(root + os.sep) and
             not path.startswith(data + os.sep) and path != target):
            os._exit(92)
sys.addaudithook(guard)
runpy.run_path(sys.argv[1], run_name="__main__")
"""


class Matrix:
    def __init__(self, base):
        self.base = base
        self.cases, self.trees, self.data, self.env = setup(base)
        self.git = [c for c in self.cases if c.tree]
        self.docs = [c for c in self.cases if not c.tree]
        self.traces = []
        self.evidence = {}

    def launch(self, c):
        cmd = [sys.executable, "-I", "-B"]
        if c.target:
            cmd += ["-c", AUDIT, str(HOOK), c.target]
        else:
            cmd.append(str(HOOK))
        return subprocess.Popen(cmd, cwd=c.cwd, env=self.env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def batch(self, label, calls):
        # All children are alive, blocked on stdin, before any input is released.
        calls = list(calls)
        procs = [self.launch(c) for c, _ in calls]
        assert all(p.poll() is None for p in procs), label
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=len(calls)) as pool:
            jobs = [pool.submit(p.communicate, encode(event), timeout=45)
                    for p, (_, event) in zip(procs, calls)]
            results = []
            for (c, e), p, job in zip(calls, procs, jobs):
                out, err = job.result()
                assert p.returncode == 0 and not err, (label, c.label, p.returncode, err[:150])
                value = json.loads(out)
                assert "unavailable or incomplete" not in str(value), (c.label, label, value)
                results.append(value)
        self.traces.append(dict(stage=label, contexts=[c.label for c, _ in calls],
                                processes=len(procs), elapsed_ms=round((time.monotonic()-started)*1000)))
        return results

    def all(self, label, func, group=None):
        return self.batch(label, [(c, func(c)) for c in (self.cases if group is None else group)])

    def rows(self, sql):
        with closing(sqlite3.connect(f"{(self.data / 'checks.sqlite3').as_uri()}?mode=ro", uri=True)) as db:
            return db.execute(sql).fetchall()

    def states(self):
        states = {task: json.loads(raw) for task, raw in self.rows("SELECT id,state FROM tasks")}
        assert set(states) == {c.task for c in self.cases}
        return {c.label: states[c.task] for c in self.cases}

    def assert_phase(self, phase, group=None):
        states = self.states()
        for c in group or self.cases:
            assert states[c.label]["phase"] == phase, (c.label, phase, states[c.label]["phase"])

    def meta(self, c, name, role=None):
        path = self.base / (c.actor(name) + ".jsonl")
        meta = {"type": "session_meta", "payload": {"id": c.actor(name), "source": {"subagent": {
            "thread_spawn": {"parent_thread_id": c.session, "depth": 1, "agent_path": "/root/" + name,
                             "agent_role": f"awc_{role or name}"}}}}}
        if not path.exists():
            path.write_text(encode(meta) + "\n")
        return str(path)

    def begin(self, name, role, group=None):
        group = group or self.cases
        responses = self.all("pre-" + name,
                             lambda c: c.event("PreToolUse", **c.spawn(name, role)), group)
        assert all(v == {} for v in responses), (name, responses)
        # Exercise both orderings for the spawn confirmation and native start.
        def step(c, start):
            if start:
                return c.event("SubagentStart", **c.child(name, role), transcript_path=self.meta(c, name, role))
            return c.event("PostToolUse", **c.spawn(name, role),
                           tool_response=encode({"task_name": "/root/" + name}))
        for index in (0, 1):
            self.all("start-" + name + str(index), lambda c: step(c, c.number % 2 == index), group)

    def verdict(self, c, name, role, verdict, owner=None):
        note = {"role": role, "verdict": verdict, "evidence": "identical observation"}
        if c.label in self.evidence:
            note["observation"] = self.evidence[c.label]
        return (owner or c).event("SubagentStop", **c.child(name, role),
                                 agent_transcript_path=self.meta(c, name, role),
                                 last_assistant_message=encode(note))

    def finish(self, name, role, verdict="approve", group=None):
        self.all("finish-" + name, lambda c: self.verdict(c, name, role, verdict), group)

    def metrics(self, name=None):
        def event(c):
            return c.event("PostModelRequest", **(c.child(name) if name else {}),
                           request_id="same-request", attempt_number=1, model="fixture",
                           status="completed", thread_id=c.actor(name) if name else c.session,
                           duration_ms=1000+c.number, token_usage={"input_tokens": 100+c.number,
                           "cached_input_tokens": c.number, "output_tokens": c.number * 2})
        self.batch("usage-" + str(name), [(c, event(c)) for c in self.cases for _ in range(2)])

    def push(self, c, later=False):
        command = PUSH
        if later and c.tree:
            def read(*args):
                return subprocess.check_output(["git", *args], cwd=c.cwd, env=self.env, text=True).strip()
            url = read("remote", "get-url", "--push", "origin")
            command = "git push -- " + url + " " + read("rev-parse","HEAD") + ":" + read("symbolic-ref","HEAD")
        return c.event("PreToolUse", turn_id="send" if later else "root-turn",
                       tool_name="Bash", tool_input={"command": command}, tool_use_id="same-push")

    def lint_contention(self):
        # A controlled fake Ruff returns exactly one diagnostic. It waits until
        # all other sessions have committed telemetry to this same database.
        lint = self.base / "fixture-ruff"
        lint.write_text("#!" + sys.executable + " -I\n" + """
from pathlib import Path
import json, sys, time
base = Path(__file__).parent
if (base / "group-check").exists():
    print(json.dumps([{"filename":"artifact.py","location":{"row":1},"code":"F902",
                       "message":"probe-" + Path.cwd().name}]))
    sys.exit(1)
if (base / "hold").exists():
    (base / "ready").touch()
    deadline = time.monotonic() + 13
    while (base / "hold").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    print(json.dumps([{"filename":"artifact.py","location":{"row":1},"code":"F901","message":"fixture only"}]))
    sys.exit(1)
print("[]")
""")
        lint.chmod(0o700)
        (self.data / "local_checks.json").write_text(encode({
            "projects": {str(self.trees[t]): {"ruff": str(lint)} for t in ("P", "Q")}}))
        (self.base / "hold").touch()
        c = self.git[0]
        with ThreadPoolExecutor(max_workers=1) as pool:
            held = pool.submit(self.batch, "hold-P1-linter", [(c, c.event(
                "PreToolUse", **c.spawn("lint", "critic")))])
            try:
                deadline = time.monotonic() + 15
                while not (self.base / "ready").exists() and not held.done() and time.monotonic() < deadline:
                    time.sleep(0.02)
                assert (self.base / "ready").exists(), "did not enter project linter"
                others = self.cases[1:]
                self.all("free-writers", lambda case: case.event(
                    "PostModelRequest", request_id="other", status="failed", token_usage=None), others)
                assert not held.done(), "other sessions waited for the project linter"
                rows = self.rows("SELECT task,input_tokens,duration_ms FROM usage WHERE status='failed'")
                assert set(rows) == {(case.task, None, None) for case in others}
            finally:
                (self.base / "hold").unlink(missing_ok=True)
            result = held.result()[0]
            assert "F901" in str(result) and "deny" in str(result), result
        self.assert_phase("work")
        assert not self.states()["P1"]["pending"]
        # Two project-specific failures in the same wave, including nested directories.
        configured = [c for c in self.git if c.tree in ("P","Q")]
        flag = self.base / "group-check"
        flag.touch()
        try:
            responses = self.all("parallel-project-linters", lambda c: c.event(
                "PreToolUse", **c.spawn("project_lint", "critic")), configured)
            for case, response in zip(configured, responses):
                assert "deny" in str(response) and "probe-" + case.tree in str(response)
                assert "probe-" + ("P" if case.tree == "Q" else "Q") not in str(response)
        finally:
            flag.unlink()
        assert all(not state["pending"] for state in self.states().values())

    def cross(self):
        baseline = self.states()
        events = self.rows("SELECT count(*) FROM events")
        for shift in range(1, len(self.cases)):
            pairs = [(c, self.cases[(i+shift) % len(self.cases)]) for i, c in enumerate(self.cases)]
            self.batch("foreign-stop-%02d" % shift, [
                (dest, self.verdict(source, "critic", "critic", "defect", dest))
                for source, dest in pairs])
            self.batch("foreign-approve-%02d" % shift, [
                (dest, self.verdict(source, "critic", "critic", "approve", dest))
                for source, dest in pairs])
            self.batch("foreign-metric-%02d" % shift, [
                (dest, dest.event("PostModelRequest", **source.child("critic"), request_id="other-session",
                                  status="completed", duration_ms=999, token_usage={"input_tokens":999}))
                for source, dest in pairs])
            denied = self.batch("foreign-send-%02d" % shift, [
                (dest, self.push(dest) | source.child("critic")) for source, dest in pairs])
            assert all("deny" in str(r) for r in denied)
        assert self.states() == baseline
        assert self.rows("SELECT count(*) FROM events") == events

    def prove_usage(self):
        rows = self.rows("SELECT task,agent,role,input_tokens,cached_tokens,output_tokens,duration_ms "
                         "FROM usage WHERE status='completed'")
        expected = {(c.task, sha(c.actor(name) if name else c.session), name or "main",
                     100+c.number, c.number, 2*c.number, 1000+c.number)
                    for c in self.cases for name in (None, "critic", "verifier")}
        assert len(rows) == len(expected) and set(rows) == expected
        for c in self.cases:
            state = self.states()[c.label]
            assert state["critic"] == sha(c.actor("critic")) and state["verifier"] == sha(c.actor("retry"))
            assert all(sha(c.actor(name)) in state["agents"] for name in ("critic", "verifier", "retry"))
            expected_agents = 6 if c.tree else 3
            assert len(state["agents"]) == expected_agents
            assert state["evidence"] == [self.evidence[c.label]]

    def run(self):
        self.all("start", lambda c: c.event("UserPromptSubmit", prompt=(
            "Checks: long" if c.tree else "Checks: text " + c.target) + "\n" + PROMPT))
        self.assert_phase("architect", self.git)
        self.assert_phase("work", self.docs)
        initial = self.states()
        assert len({initial[c.label]["version"] for c in self.git}) == 1
        assert len({initial[c.label]["version"] for c in self.docs}) == 1
        self.metrics()
        self.begin("architect", "architect", self.git)
        self.finish("architect", "architect", group=self.git)
        for name in ("worker1", "worker2"):
            self.begin(name, "worker", self.git)
        self.batch("simultaneous-workers", [(c, self.verdict(c, n, "worker", "approve"))
                                            for c in self.git for n in ("worker2", "worker1")])
        assert all(self.states()[c.label]["workers"] == 2 for c in self.git)
        self.lint_contention()
        self.begin("critic", "critic")
        self.metrics("critic")
        self.cross()
        self.finish("critic", "critic")
        self.assert_phase("verify")
        self.begin("verifier", "verifier")
        self.metrics("verifier")
        self.finish("verifier", "verifier", "missing")
        self.assert_phase("missing")
        for shift in range(1, len(self.cases)):
            self.batch("foreign-tool-%02d" % shift, [
                (dest, dest.event("PostToolUse", **source.child("verifier"), tool_name="Bash",
                                  tool_input={"command":"cat report.md"}, tool_use_id="late",
                                  tool_response={"exit_code":0, "stdout":DOCUMENT}))
                for i,source in enumerate(self.cases)
                for dest in [self.cases[(i+shift) % len(self.cases)]]])
        assert all(not state["evidence"] for state in self.states().values())
        # A tool observation is local even with byte-identical output and call IDs.
        def proof(c):
            path = c.target or ("result.txt" if c.label in ("Pa","Pb") else "a/result.txt")
            return dict(tool_name="Bash", tool_input={"command":"cat " + path}, tool_use_id="identical-call")
        for members in (self.cases[::2], self.cases[1::2]):
            self.all("start-collect", lambda c: c.event("PreToolUse", **proof(c)), members)
            self.all("collect", lambda c: c.event("PostToolUse", **proof(c),
                     tool_response={"exit_code":0, "stdout":DOCUMENT}), members)
            states = self.states()
            for c in members:
                self.evidence[c.label], = states[c.label]["evidence"]
            for c in self.cases:
                if c.label not in self.evidence:
                    assert not states[c.label]["evidence"]
        assert len(set(self.evidence.values())) == len(self.cases)
        self.begin("retry", "verifier")
        self.finish("retry", "verifier")
        self.assert_phase("approved")
        self.prove_usage()
        assert all("deny" in str(r) for r in self.all("preflight", self.push))
        # Positive completion before any physical mutation. No actual Git push.
        assert all(r == {} for r in self.all("stop", lambda c: c.event("Stop")))
        self.assert_phase("approved")
        assert self.rows("SELECT count(*) FROM tasks WHERE active=1") == [(0,)]
        authorized = {"P1", "Pb", "W"}
        self.all("authorize", lambda c: c.event("UserPromptSubmit", turn_id="send",
                 prompt="Checks: push origin HEAD"), [c for c in self.cases if c.label in authorized])
        results = self.all("isolated-push", lambda c: self.push(c, c.label in authorized),
                           [c for c in self.cases if c.label not in {"Pb","W"}])
        assert results[0] == {} and all("deny" in str(v) for v in results[1:]), results
        (self.trees["P"] / "artifact.py").write_text("value = 2\n")
        physical = [c for c in self.cases if c.label in {"Pb","W"}]
        changed, separate = self.all("shared-tree-versus-worktree", lambda c: self.push(c, True), physical)
        assert "deny" in str(changed) and separate == {}, (changed, separate)
        assert self.states()["Pb"]["critic"] is None
        assert self.states()["W"]["phase"] == "approved"
        self.text_change()
        assert self.rows("PRAGMA integrity_check") == [("ok",)]
        assert len(list(self.data.glob("*.sqlite3"))) == 1
        return self.report()

    def text_change(self):
        # Reopen three independent tasks sharing HOME. Two name the same artifact.
        cases = self.docs[:3]
        # Observations were collected for the preceding tasks only.
        for c in cases:
            self.evidence.pop(c.label, None)
        self.all("text-again", lambda c: c.event("UserPromptSubmit", turn_id="repeat",
                 prompt="Checks: text " + c.target + "\n" + PROMPT), cases)
        def replay(c, kind, **kwargs):
            return c.event(kind, **({"turn_id":"repeat"} | kwargs))
        for role in ("critic", "verifier"):
            name = role + "_next"
            self.all("text-pre", lambda c: replay(c,"PreToolUse", **c.spawn(name,role)), cases)
            self.all("text-post", lambda c: replay(c,"PostToolUse", **c.spawn(name,role),
                     tool_response=encode({"task_name":"/root/"+name})), cases)
            self.all("text-start", lambda c: replay(c,"SubagentStart", **c.child(name, role),
                     transcript_path=self.meta(c, name, role)), cases)
            self.finish(name, role, group=cases)
        states = self.rows("SELECT state FROM tasks WHERE active=1 AND turn='" + sha("repeat") + "'")
        phases = [json.loads(raw)["phase"] for raw, in states]
        assert phases == ["approved"] * 3, phases
        (cases[0].cwd / "report.md").write_text("physical revision\n")
        results = self.all("shared-text-versus-other", lambda c: replay(c, "Stop"), cases)
        assert [v.get("decision") for v in results] == ["block","block",None], results

    def report(self):
        def relation(a,b):
            if a.tree and b.tree:
                if a.cwd == b.cwd:
                    return "one Git cwd"
                if a.tree == b.tree:
                    return "same tree, different directories"
                if {a.tree,b.tree} == {"P","W"}:
                    return "linked worktrees"
                return "different projects"
            if a.tree or b.tree:
                return "Git and HOME" if (a.target and a.label.startswith("H") or
                                          b.target and b.label.startswith("H")) else "Git and outside"
            if a.cwd == b.cwd:
                return "one HOME" if a.label.startswith("H") else "one outside cwd"
            return "HOME and outside" if any(c.label.startswith("H") for c in (a,b)) else "different outside cwd"

        return dict(kind="synthetic hook events, real packaged processes", sqlite="one database, integrity ok",
                    contexts=[dict(case=c.label, task=c.task, tree=c.tree or None,
                                   attempts=3 if c.number == 1 else 4, completed=3,
                                   input_tokens=3*(100+c.number), cached=3*c.number,
                                   output_tokens=6*c.number, measured_fixture_ms=3*(1000+c.number))
                              for c in self.cases],
                    controls=["independent approvals", "wrong child rejection", "scope-specific evidence IDs",
                              "duplicate usage and missing observations", "concurrent writer during held fake Ruff",
                              "isolated one-shot push authorization, no execution", "shared file invalidation",
                              "no directory enumeration or Git process in text hooks"],
                    pair_controls=["foreign-stop", "foreign-approve", "foreign-metric", "foreign-send", "foreign-tool"],
                    pairs=[dict(source=a.label, destination=b.label, combination=relation(a,b), status="pass",
                                shift=(b.number-a.number) % len(self.cases),
                                foreign_stop_stage="foreign-stop-%02d" % ((b.number-a.number) % len(self.cases)))
                           for a,b in itertools.permutations(self.cases,2)],
                    processes=sum(t["processes"] for t in self.traces), stages=self.traces)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="checks-matrix-") as directory:
        result = Matrix(Path(directory).resolve()).run()
    with args.out.open("x", encoding="utf-8") as out:
        json.dump(result, out, indent=2)
        out.write("\n")
    print(len(result["contexts"]), "contexts,", len(result["pairs"]), "ordered pairs,",
          result["processes"], "packaged hook processes: PASS")


if __name__ == "__main__":
    main()
