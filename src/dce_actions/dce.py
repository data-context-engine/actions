"""dce: install dce, then build, diff, publish, validate and eval the context.

Subcommands: install (the release only), setup (install, conn file, config), run (the dce steps).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .installer import ReleaseInstaller
from .runtime import ActionError, Runtime

RELEASE_REPO = "data-context-engine/homebrew-tap"
TAG_PREFIX = "dce-v"
DEFAULT_CONFIGS = ("dce.yaml", "dce/dce.yaml")  # the search order of dce
SUMMARY_LIMIT = 900 * 1024  # GitHub rejects a step summary over 1024 KB and cancels the step


def diff_summary(diff: str, limit: int = SUMMARY_LIMIT) -> str:
    """Return the step summary of the diff, cut at a line end to fit in limit bytes."""
    summary = f"## dce diff\n\n{diff}"
    data = summary.encode("utf-8")
    if len(data) <= limit:
        return summary
    note = f"\n\n_Truncated: the diff is {len(data) // 1024} KB. The step summary shows the first {limit // 1024} KB._\n"
    head = data[: limit - len(note.encode("utf-8"))].decode("utf-8", errors="ignore")
    return head[: head.rfind("\n") + 1].rstrip() + note


@contextmanager
def group(title: str):
    print(f"::group::{title}", flush=True)
    try:
        yield
    finally:
        print("::endgroup::", flush=True)


@dataclass
class Dce:
    bin: str
    config: str
    conn: str

    def env(self, **extra: str) -> dict[str, str]:
        return {**os.environ, "DCE_CONN": self.conn, **extra}

    def args(self, *args: str) -> list[str]:
        return [self.bin, *(["--config", self.config] if self.config else []), *args]

    def call(self, *args: str, **extra_env: str) -> None:
        if subprocess.run(self.args(*args), env=self.env(**extra_env)).returncode != 0:
            raise ActionError(f"dce {' '.join(args[:2])} failed")

    def build(self, sources: list[str]) -> str:
        """Stream the output and return the path on the 'artifact <path>' line."""
        cmd = self.args("context", "build", "--yes", *(["--source", ",".join(sources)] if sources else []))
        artifact = ""
        with subprocess.Popen(cmd, env=self.env(), stdout=subprocess.PIPE, text=True, bufsize=1) as proc:
            for line in proc.stdout:
                sys.stdout.write(line)
                if line.startswith("artifact "):
                    artifact = line[len("artifact ") :].strip()
        if proc.returncode != 0:
            raise ActionError("dce context build failed")
        if not artifact:
            raise ActionError("dce context build printed no artifact path")
        return artifact

    def diff(self, artifact: str) -> str:
        # dce can cut a value mid-character, so replace invalid UTF-8 rather than fail the job.
        out = subprocess.run(
            self.args("context", "diff", "--format", "md", "current", artifact),
            env=self.env(),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
        )
        if out.returncode != 0:
            raise ActionError(f"dce context diff failed: {out.stderr.strip()[-500:]}")
        return out.stdout


def resolve_config(config: str, cwd: Path) -> str:
    if config:
        return config
    return next((c for c in DEFAULT_CONFIGS if (cwd / c).is_file()), "")


def needs_uv(config_path: Path, sources: list[str]) -> bool:
    """True when the dbt source runs and dce.yaml has a dbt_core version to install."""
    if sources and "dbt" not in sources:
        return False
    if not config_path.is_file():
        return False
    return re.search(r"^\s+dbt_core:", config_path.read_text(encoding="utf-8"), re.MULTILINE) is not None


def install(rt: Runtime) -> Path:
    dest = Path(rt.env.get("RUNNER_TEMP", ".")) / "dce-bin"
    local = rt.input("bin")
    if local:
        dest.mkdir(parents=True, exist_ok=True)
        target = dest / "dce"
        shutil.copyfile(local, target)
        target.chmod(0o755)
    else:
        installer = ReleaseInstaller(RELEASE_REPO, "dce", token=rt.input("github_token"))
        tag = installer.resolve_prefixed(rt.input("version", "latest"), TAG_PREFIX)
        target = installer.install(tag, dest)
    out = subprocess.run([str(target), "version"], capture_output=True, text=True).stdout.strip()
    version = out.splitlines()[0] if out else ""
    print(f"dce installed: {target} ({version})")
    path_file = rt.env.get("GITHUB_PATH")
    if path_file:
        with open(path_file, "a", encoding="utf-8") as fh:
            fh.write(f"{dest}\n")
    rt.set_output("bin", str(target))
    rt.set_output("version", version)
    return target


def conn_file(conn: str, tmp: Path) -> str:
    """Return conn when it is a file path, else write the content to a 0600 file in tmp."""
    try:
        if "\n" not in conn and Path(conn).is_file():
            return conn
    except OSError:  # content that is too long for a file name
        pass
    path = tmp / "dce-conn.yaml"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(conn + "\n")
    return str(path)


def setup(rt: Runtime) -> None:
    conn = rt.input("conn") or rt.env.get("DCE_CONN", "").strip()
    if not conn:
        raise ActionError("set input 'conn' or env DCE_CONN to the conn file content (or a path to it)")

    install(rt)

    conn = conn_file(conn, Path(rt.env.get("RUNNER_TEMP", ".")))

    cwd = Path.cwd()
    config = resolve_config(rt.input("config"), cwd)
    rt.set_output("conn", conn)
    rt.set_output("config", config)
    rt.set_output("need_uv", str(needs_uv(cwd / config, rt.list_input("source")) if config else False).lower())


def run(rt: Runtime) -> None:
    dce = Dce(bin=rt.input("bin", required=True), config=rt.input("config"), conn=rt.input("conn", required=True))

    with group("dce context build"):
        artifact = dce.build(rt.list_input("source"))
    rt.set_output("artifact", artifact)

    # The diff runs before publish, so it shows what this build changes: "+" is what it adds.
    with group("dce context diff"):
        try:
            diff = dce.diff(artifact)
        except ActionError as exc:
            rt.warning(f"dce: {exc}")
            diff = ""
    if diff:
        diff_file = Path(rt.env.get("RUNNER_TEMP", ".")) / "dce-diff.md"
        diff_file.write_text(diff, encoding="utf-8")
        rt.set_output("diff_file", str(diff_file))
        rt.summary(diff_summary(diff))

    if not rt.bool_input("publish", default=True):
        print("publish is false: build and diff only")
        return

    with group("dce context publish"):
        dce.call("context", "publish", "--artifact", artifact)
    with group("dce context validate"):
        dce.call("context", "validate", "--stage", "published")

    tags = rt.input("eval_tags")
    if tags:
        key = rt.input("eval_api_key") or rt.env.get("DCE_EVAL", "").strip()
        if not key:
            rt.notice("dce: eval_tags is set, but DCE_EVAL is empty; evals skipped")
            return
        with group("dce eval run"):
            # The claude harness reads its login from ANTHROPIC_API_KEY.
            dce.call("eval", "run", "--tags", tags, ANTHROPIC_API_KEY=key)


COMMANDS = {"install": install, "setup": setup, "run": run}

if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command not in COMMANDS:
        raise SystemExit(f"usage: python3 -m dce_actions.dce {{{','.join(COMMANDS)}}}")
    Runtime().run(COMMANDS[command])
