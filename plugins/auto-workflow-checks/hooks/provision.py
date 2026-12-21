"""Install locked tools in private, versioned directories on activation only."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import time

import local_checks as local

LOCKS = Path(__file__).resolve().parents[1] / "tools"
GROUPS = {
    "python": ("ruff", "flake8", "mypy", "black", "isort"),
    "javascript": ("node", "pyright", "eslint", "biome"),
}
LOCKFILE = {"python": "requirements.txt", "javascript": "package-lock.json"}
NODE = "v24.24.0"
# https://nodejs.org/dist/v24.24.0/SHASUMS256.txt, official .tar.xz distributions.
NODE_SHA256 = {
    "darwin-arm64": "b44dda7ea8b483f634fc68905757ce3f75f20a52467d748a12dfc364eb605960",
    "darwin-x64": "9f749d88dc6e897408052afabe47634f9543b3f79a1e019324cbc8adba4c4862",
    "linux-arm64": "1d72b6c0f94bed300f455af7a57c373b1b899cf6768c51176b336a200db5de31",
    "linux-x64": "e18f625c59096773a08eabc889e41a9b44a265478ca3ad36441b66f8216dde17",
}


def _platform():
    machine = os.uname().machine.lower()
    arch = {"aarch64": "arm64", "x86_64": "x64"}.get(machine, machine)
    return f"{sys.platform}-{arch}"


def _prefix(group, ya=None):
    if group == "arc":
        import arc_style
        identity = (str(ya), local._stamp(os.stat(ya)), arc_style.FORMATTERS)
        content = b"standalone-with-resource-stamps"
    else:
        identity = (sys.version, os.path.realpath(sys.executable)) if group == "python" else (NODE, NODE_SHA256)
        content = (LOCKS / LOCKFILE[group]).read_bytes()
    key = hashlib.sha256(json.dumps([1, _platform(), identity]).encode() + content).hexdigest()
    return f"{group}-{key[:24]}-"


def _owned(path):
    info = path.lstat()
    return (stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
            and not info.st_mode & 0o077)


def _active(base, group):
    # The link is a single, private generation name. Never resolve a supplied path.
    try:
        name = os.readlink(base / group)
    except FileNotFoundError:
        return None
    if re.fullmatch(group + "-[0-9a-f]{24}-[a-z0-9_]+", name):
        try:
            if _owned(base / name):
                return base / name
        except FileNotFoundError:
            return None  # The user or OS removed a generation. Rebuild on activation.
    raise local.CheckError("Invalid tool reference.")


def _program(directory, name, root):
    binary = directory / "bin" / name
    try:
        if binary.resolve(strict=True).is_relative_to(directory) and local.installed_tool(binary, root):
            return binary
    except (OSError, RuntimeError):
        pass
    return None


def managed(name, root, data, generations=None):
    """Read-only fast path. Never install, lock or use a partially built generation."""
    base = data.resolve() / "managed"
    group = next((key for key, names in GROUPS.items() if name in names), None)
    if not group:
        return None
    if generations is None:
        generations = {}
    if group not in generations:
        directory = None
        if os.path.lexists(base):
            if not _owned(base):
                raise local.CheckError("Unsafe tool directory.")
            directory = _active(base, group)
            if directory and not directory.name.startswith(_prefix(group)):
                raise local.CheckError("Tool update incomplete.")
            if not directory and os.path.lexists(base / group):
                raise local.CheckError("Missing tool set.")
        generations[group] = directory
    directory = generations[group]
    if directory is None:
        return None
    binary = _program(directory, name, root)
    if not binary:
        raise local.CheckError("Missing managed tool.")
    return binary


def arc_cache(data, ya):
    """Return one complete native generation matching this installed ya."""
    import arc_style
    base = data.resolve() / "managed"
    current = _active(base, "arc") if base.exists() and _owned(base) else None
    if (not current or not current.name.startswith(_prefix("arc", ya))
            or not all(_program(current, n, base / "probe") and arc_style.ready(current, current / "bin" / n)
                       for n in arc_style.FORMATTERS)):
        raise local.CheckError("Arc formatter set unavailable.")
    return current


def _run(args, directory, private, deadline):
    env = {
        "HOME": str(private), "PATH": "/usr/bin:/bin", "TMPDIR": str(private),
        "PIP_CONFIG_FILE": os.devnull, "LC_ALL": "C", "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1", "npm_config_userconfig": os.devnull,
        "npm_config_globalconfig": str(private / "empty.npmrc"),
        "npm_config_cache": str(private / "npm-cache"),
    }
    status, _, _ = local.linters.bounded_process(
        "tool installation", list(map(str, args)), directory, deadline, env,
    )
    if status:
        raise local.CheckError("Tool installation failed.")


def _python(directory, private, deadline):
    _run([sys.executable, "-I", "-B", "-m", "venv", directory], private, private, deadline)
    _run([directory / "bin/python", "-I", "-B", "-m", "pip", "--isolated",
          "--disable-pip-version-check", "--no-input", "--no-cache-dir",
          "--retries", "1", "--timeout", "15", "install", "-q",
          "--index-url", "https://pypi.org/simple", "--require-hashes",
          "--only-binary=:all:", "--no-compile", "-r", LOCKS / LOCKFILE["python"]],
         directory, private, deadline)


def _node(directory, private, deadline):
    import tarfile
    import urllib.request

    platform = _platform()
    if platform not in NODE_SHA256:
        raise local.CheckError("No matching Node distribution.")
    label = f"node-{NODE}-{platform}"
    source = f"https://nodejs.org/dist/{NODE}/{label}.tar.xz"
    archive = private / "node.tar.xz"
    with urllib.request.urlopen(source, timeout=20) as stream, archive.open("xb") as out:
        if stream.url != source:
            raise local.CheckError("Unexpected Node download location.")
        while chunk := stream.read(1024 * 256):
            if out.tell() + len(chunk) > 64 * 1024 * 1024 or time.monotonic() >= deadline:
                raise local.CheckError("Node download exceeded its limit.")
            out.write(chunk)
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != NODE_SHA256[platform]:
            raise local.CheckError("Node archive checksum mismatch.")
    with tarfile.open(archive, "r:xz") as tar:
        members = (m for m in tar if m.isfile() and (
            m.name == label + "/bin/node" or m.name.startswith(label + "/lib/node_modules/npm/")
        ))
        tar.extractall(private, members=members, filter="data")
    node = directory / "bin/node"
    node.parent.mkdir()
    (private / label / "bin/node").rename(node)
    return node, private / label / "lib/node_modules/npm/bin/npm-cli.js"


def _javascript(directory, private, deadline):
    raw = (LOCKS / LOCKFILE["javascript"]).read_bytes()
    packages = json.loads(raw)["packages"]
    for key, package in packages.items():
        if key and (not package["resolved"].startswith("https://registry.npmjs.org/")
                    or not package["integrity"].startswith("sha512-")):
            raise local.CheckError("Unpinned package.")
    node, npm = _node(directory, private, deadline)
    (directory / "package-lock.json").write_bytes(raw)
    (directory / "package.json").write_text(json.dumps(packages[""] | {"private": True}))
    _run([node, npm, "ci", "--registry=https://registry.npmjs.org/", "--ignore-scripts",
          "--no-audit", "--no-fund", "--no-update-notifier", "--no-progress",
          "--fetch-retries=1", "--fetch-timeout=20000", "--loglevel=error"],
         directory, private, deadline)
    for name in GROUPS["javascript"]:
        if name != "node":
            (directory / "bin" / name).symlink_to(Path("../node_modules/.bin") / name)


def _build(base, group, prefix, deadline, ya=None):
    import shutil
    import tempfile

    # venv launchers embed absolute paths. Move only the active reference.
    directory = Path(tempfile.mkdtemp(dir=base, prefix=prefix))
    try:
        with tempfile.TemporaryDirectory(dir=base, prefix="install-") as work:
            private = Path(work)
            if group == "arc":
                import arc_style
                arc_style.prepare(ya, directory, private, deadline)
                if prefix != _prefix("arc", ya):
                    raise local.CheckError("Arc tools changed during setup.")
                names = arc_style.FORMATTERS
            else:
                installer = _python if group == "python" else _javascript
                installer(directory, private, deadline)
                names = GROUPS[group]
            for name in names:
                binary = _program(directory, name, private)
                if not binary:
                    raise local.CheckError("Missing or unsafe installation.")
                if group == "arc":
                    continue  # These binaries are selected and invoked by ya.
                cmd = [binary, "--version-number" if name == "isort" else "--version"]
                if group == "javascript" and name != "node":
                    cmd.insert(0, directory / "bin/node")
                _run(cmd, directory, private, deadline)
        link = directory / "activate"
        link.symlink_to(directory.name)
        os.replace(link, base / group)
    except Exception:
        shutil.rmtree(directory, ignore_errors=True)
        raise


def _needed(base, group, root):
    import discovery

    active = _active(base, group)
    if active:
        prefix = _prefix(group)
        if active.name.startswith(prefix) and all(_program(active, n, base / "probe") for n in GROUPS[group]):
            return None
        return prefix
    for name in GROUPS[group]:
        try:
            discovery.program(name, root, base.parent, external_only=True)
        except discovery.Incomplete:
            return _prefix(group)
    return None


def _native_client(root):
    """Prepare native resources only on an Arc mount or a recognized Arc installation."""
    import arc_style
    try:
        local.vcs_executable("arc", root)
        ya = arc_style.resolve(root)
    except (OSError, local.CheckError):
        return None
    if local.marker(root) == "arc" or Path(ya).is_relative_to(Path.home().resolve() / ".ya/tools"):
        return ya
    return None


def ensure(data, cwd):
    """Serialize activation across native sessions. Keep each last good set on failure."""
    import discovery
    import fcntl
    from concurrent.futures import ThreadPoolExecutor

    base = data.resolve() / "managed"
    if local.boundary(base)[0]:
        raise local.CheckError("Managed tools must be outside version control.")
    base.mkdir(mode=0o700, exist_ok=True)
    if not _owned(base):
        raise local.CheckError("Unsafe tool directory.")
    deadline = time.monotonic() + 150
    fd = os.open(base, local.DIRECTORY_FLAGS)
    failures = []
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise local.CheckError("Another session is still preparing tools.")
                time.sleep(0.1)
        root = discovery.workspace(cwd) or cwd
        jobs = {}
        with ThreadPoolExecutor(max_workers=3) as pool:
            for group in GROUPS:
                if prefix := _needed(base, group, root):
                    jobs[group] = pool.submit(_build, base, group, prefix, deadline)
            if ya := _native_client(root):
                # Reject foreign references, but repair a missing or outdated tool set.
                active = _active(base, "arc")
                try:
                    ready = active and arc_cache(data, ya)
                except local.CheckError:
                    ready = False
                if not ready:
                    jobs["arc"] = pool.submit(_build, base, "arc", _prefix("arc", ya), deadline, ya)
            for group, job in jobs.items():
                try:
                    job.result()
                except Exception:
                    # Never expose manager output or local paths to the provider.
                    failures.append(group)
    finally:
        os.close(fd)
    return failures
