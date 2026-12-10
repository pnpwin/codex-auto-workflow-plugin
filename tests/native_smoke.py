"""CLI integration: local install, hook discovery and trust in a disposable profile."""
import json
from pathlib import Path
import subprocess
import tempfile
import time

from native_probe import RPC, env_for

ROOT = Path(__file__).resolve().parents[1]
FLAGS = ["--json"]
VARIANTS = {"auto-workflow": "suggest", "auto-workflow-goals": "automatic"}
EVENTS = {"userPromptSubmit", "subagentStart"}

def cmd(env, *args):
    return subprocess.run(["codex", *args], env=env,
                          cwd=ROOT, timeout=15, capture_output=True, text=True, check=True).stdout

def discovered_hooks(env, name):
    rpc = RPC("codex", env, ROOT, time.monotonic() + 15, lambda _: None)
    try:
        rpc.initialize()
        hooks = rpc.call("hooks/list", {"cwds":[str(ROOT)]})["data"][0]["hooks"]
        matching = [hook for hook in hooks if hook.get("pluginId") == name]
        assert len(matching) == len(EVENTS)
        return {hook["eventName"]: hook for hook in matching}
    finally:
        rpc.close()

def smoke(plugin, edition):
    name = f'{plugin}@auto-workflow-local'
    with tempfile.TemporaryDirectory(prefix="auto-workflow-smoke-") as temp:
        env = env_for(Path(temp))
        config = Path(env["CODEX_HOME"]) / "config.toml"
        config.write_text('cli_auth_credentials_store = "file"\n'
                          '[features]\nremote_plugin = false\n'
                          '[analytics]\nenabled = false\n')
        assert json.loads(cmd(env,"plugin","marketplace","add",str(ROOT),*FLAGS))["marketplaceName"]=="auto-workflow-local"
        assert json.loads(cmd(env,"plugin","add",name,*FLAGS))["pluginId"]==name
        hooks = discovered_hooks(env, name)
        assert hooks.keys() == EVENTS
        for hook in hooks.values():
            assert hook["source"] == "plugin" and hook["handlerType"] == "command"
            route = Path(hook["sourcePath"]).with_name("route.py")
            assert route.read_bytes() == (ROOT / "src/route.py").read_bytes()
            assert (route.parent.parent / "LICENSE").read_bytes() == (ROOT / "LICENSE").read_bytes()
            assert hook["command"] == f'python3 -I "$PLUGIN_ROOT/hooks/route.py" {edition}'
        # Trust the two verified handlers only in disposable CODEX_HOME.
        with config.open("a") as f:
            for hook in hooks.values():
                declare, content = hook["currentHash"].split("/", 1)
                f.write("\n[hooks.state." + json.dumps(hook["key"]) + "]\n"
                        "trusted_hash = " + json.dumps(declare) + "\n"
                        "trusted_content_hash = " + json.dumps(content) + "\n")
        assert all(hook["trustStatus"] == "trusted" for hook in discovered_hooks(env, name).values())
        print(f"{name}: native install, discovery and exact hook trust: PASS", flush=True)

def main():
    for plugin, edition in VARIANTS.items():
        smoke(plugin, edition)

if __name__=="__main__":
    main()
