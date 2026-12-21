"""Install or refresh Checks from this local marketplace and prepare its tools now."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
MARKET = "auto-workflow-local"
NAME = "auto-workflow-checks"
PACKAGE = ROOT / "plugins" / NAME


def codex(home, *args):
    import local_checks
    executable = shutil.which("codex")
    if not executable or not local_checks.installed_tool(Path(executable), ROOT):
        raise SystemExit("Use an installed Codex CLI outside the project.")
    return json.loads(subprocess.check_output(
        [str(Path(executable).resolve(strict=True)), "plugin", *args, "--json"], cwd=ROOT, timeout=90,
        env=dict(os.environ, CODEX_HOME=str(home)),
    ))


def install():
    sys.path.insert(0, str(PACKAGE / "hooks"))
    import checks
    import provision
    version = json.loads((PACKAGE / ".codex-plugin/plugin.json").read_bytes())["version"]
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
    data = home / "plugins/data" / (NAME + "-" + MARKET)
    package = home / "plugins/cache" / MARKET / NAME / version
    # Even CLI discovery may write to the profile. Check before the first call.
    for path in (home, data, package):
        if (path.resolve() != path or path.is_relative_to(ROOT) or ROOT.is_relative_to(path)
                or checks.local.boundary(path)[0]):
            raise SystemExit("Use a separate Codex profile outside the checkout.")
    # Keep a pinned Git marketplace or a different checkout intact.
    current = [m for m in codex(home, "marketplace", "list")["marketplaces"] if m["name"] == MARKET]
    if current and (len(current) != 1 or Path(current[0]["root"]).resolve() != ROOT
                    or current[0]["marketplaceSource"]["sourceType"] != "local"):
        raise SystemExit("Another Auto Workflow marketplace is registered. Upgrade it through Codex.")
    if not current:
        entry = codex(home, "marketplace", "add", str(ROOT))
        if entry["marketplaceName"] != MARKET or Path(entry["installedRoot"]).resolve() != ROOT:
            raise SystemExit("Unexpected marketplace source.")
    reply = codex(home, "add", NAME + "@" + MARKET)
    if reply["pluginId"] != NAME + "@" + MARKET or reply["version"] != version:
        raise SystemExit("Installed Checks version differs from this checkout.")
    if Path(reply["installedPath"]).resolve() != package:
        raise SystemExit("Unexpected installation path.")
    checks.prepare_data(data, ROOT)
    failures = provision.ensure(data, ROOT)
    if failures:
        raise SystemExit(f"Checks {version} installed. Tool setup incomplete for {', '.join(failures)}."
                         " Check network and runtime availability and retry.")
    print(f"Checks {version} installed. Tools ready. Review the four Checks hooks in /hooks.")


if __name__ == "__main__":
    if len(sys.argv) != 1 or sys.version_info < (3, 11, 4):
        raise SystemExit("Usage with Python 3.11.4+ is python3 -I -B install_checks.py")
    os.umask(0o077)
    install()
