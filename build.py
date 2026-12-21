import json
from pathlib import Path
import sys
R = Path(__file__).resolve().parent
if sys.argv[1:] not in ([], ["--check"]):
    raise SystemExit("usage: python3 build.py [--check]")
CHECK = bool(sys.argv[1:])
HOOK_EVENTS = ("UserPromptSubmit", "SubagentStart")
CHECK_EVENTS = HOOK_EVENTS + ("PreToolUse", "PostToolUse", "SubagentStop", "Stop",
                              "PostModelRequest", "Interrupt")

def emit(path, content):
    if CHECK:
        if not path.is_file() or path.is_symlink() or path.read_bytes() != content:
            raise SystemExit(f"stale generated file: {path.relative_to(R)}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)

def put(path, data):
    emit(path, (json.dumps(data, indent=2) + "\n").encode("utf-8"))

entries = []
for name, mode, label, about in [
    ("auto-workflow", "suggest", "Auto Workflow: Plan and TODO", "Native TODO; proposes Goals without preauthorizing creation."),
    ("auto-workflow-goals", "automatic", "Auto Workflow: Opt-in Automatic Goals", "Native TODO for multi-step work and automatic Goals for outcomes that need continuation."),
    ("auto-workflow-checks", "checks", "Auto Workflow Checks", "Optional local checks and independent native review and verification for either edition."),
]:
    p = R / "plugins" / name
    checks = mode == "checks"
    put(p / ".codex-plugin/plugin.json", {
        "name": name, "version": "0.1.0" if checks else "0.4.0", "description": about, "license": "MIT",
        "hooks": "./hooks/hooks.json", "interface": {"displayName": label},
    })
    handler = "checks.py" if checks else "route.py"
    command = f'python3 -I "$PLUGIN_ROOT/hooks/{handler}"' + ("" if checks else f" {mode}")
    put(p / "hooks/hooks.json", {"hooks": {event: [{"hooks": [{
        "type": "command", "command": command, "timeout": 30 if checks else 3,
    }]}] for event in (CHECK_EVENTS if checks else HOOK_EVENTS)}})
    if checks:
        for role in ("architect", "worker", "critic", "verifier"):
            filename = f"awc_{role}.toml"
            emit(p / ".codex/agents" / filename, (R / "src/checks/agents" / filename).read_bytes())
        for module in ("checks", "local_checks", "linters", "commit_lint", "early_lint", "workflow", "suite"):
            emit(p / f"hooks/{module}.py", (R / f"src/checks/{module}.py").read_bytes())
    else:
        emit(p / "hooks/route.py", (R / "src/route.py").read_bytes())
    emit(p / "LICENSE", (R / "LICENSE").read_bytes())
    entries.append({"name": name, "source": {"source": "local", "path": f"./plugins/{name}"},
                    "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"}, "category": "Productivity"})
put(R / ".agents/plugins/marketplace.json", {"name": "auto-workflow-local",
    "interface": {"displayName": "Auto Workflow"}, "plugins": entries})
