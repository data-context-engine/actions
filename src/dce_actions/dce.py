"""dce: install dce, then build and publish the context, or send the dbt files to a DCE server.

Subcommands: install (the release only), setup (install, conn file, config), run (the dce steps).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .installer import ReleaseInstaller
from .runtime import ActionError, Runtime
from .version import Version

RELEASE_REPO = "data-context-engine/homebrew-tap"
TAG_PREFIX = "dce-v"
DEFAULT_CONFIGS = ("dce.yaml", "dce/dce.yaml")  # the search order of dce
SUMMARY_LIMIT = 900 * 1024  # GitHub rejects a step summary over 1024 KB and cancels the step
MODES = ("publish", "send")
MIN_SEND = "0.3.0"  # the first dce release with the server commands
DEFAULT_SERVER = "https://app.datacontextengine.com"
SLUG = r"[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?"  # the slug rule of the server
WORKSPACE_RE = re.compile(f"{SLUG}/{SLUG}")
REJECTED_RE = re.compile(r"^(?:(?:unauthorized|forbidden|not_found|http_40[134]):|workspace \S+ not found)")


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


@dataclass
class Sender:
    """The dce commands of send mode. No text of dce leaves it with the token."""

    bin: str
    server: str
    workspace: str

    def put(self, target_dir: str) -> dict:
        return self._call("workspace", "dbt", "put", "--dir", target_dir)

    def start(self) -> str:
        """Start a build with a publish and return the job id."""
        return str(self._call("context", "build", "--publish", "--detach")["id"])

    def watch(self, job_id: str) -> None:
        """Stream the output until the job ends."""
        error = ""
        with subprocess.Popen(
            self._args("job", "watch", job_id),
            env=self._env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        ) as proc:
            for line in proc.stdout:
                line = self._redact(line)
                sys.stdout.write(line)
                sys.stdout.flush()
                if line.startswith("dce: "):
                    error = line[len("dce: ") :].strip()
        if proc.returncode != 0:
            raise self._error("dce job watch", error)

    def _call(self, *args: str) -> dict:
        """Run a command with --json and return its reply."""
        name = " ".join(["dce", *args[: 3 if args[0] == "workspace" else 2]])
        out = subprocess.run(
            self._args(*args, "--json"), env=self._env(), capture_output=True, encoding="utf-8", errors="replace"
        )
        stderr = self._redact(out.stderr)
        sys.stderr.write(stderr)
        sys.stderr.flush()
        if out.returncode != 0:
            raise self._error(name, self._message(stderr))
        try:
            return json.loads(self._redact(out.stdout))
        except ValueError:
            raise ActionError(f"{name} printed no JSON") from None

    def _args(self, *args: str) -> list[str]:
        return [self.bin, *args, "-w", self.workspace]

    def _env(self) -> dict[str, str]:
        env = {**os.environ, "DCE_SERVER": self.server}
        env.pop("DCE_CONN", None)
        return env

    def _redact(self, text: str) -> str:
        token = os.environ.get("DCE_TOKEN", "").strip()
        return text.replace(token, "***") if token else text

    def _error(self, command: str, text: str) -> ActionError:
        message = f"{command} failed: {text}" if text else f"{command} failed"
        if REJECTED_RE.match(text):
            message += f"\nCheck that the CI token is for {self.workspace} and is not expired or revoked."
        return ActionError(message)

    @staticmethod
    def _message(stderr: str) -> str:
        """The message of the JSON error of dce, else the end of stderr."""
        for line in reversed(stderr.splitlines()):
            try:
                return str(json.loads(line)["error"]["message"])
            except (ValueError, KeyError, TypeError):
                pass
        return stderr.strip()[-500:]


def mode(rt: Runtime) -> str:
    value = rt.input("mode", "publish")
    if value not in MODES:
        raise ActionError(f"input 'mode' must be publish or send, got '{value}'")
    return value


def server_url(rt: Runtime) -> str:
    """Return the server input. http is for localhost only."""
    url = rt.input("server", DEFAULT_SERVER).rstrip("/")
    try:
        parts = urlsplit(url)
        local = parts.hostname in ("localhost", "127.0.0.1", "::1")
        secure = parts.scheme == "https" or (parts.scheme == "http" and local)
        valid = secure and bool(parts.hostname) and "@" not in parts.netloc and not any(c.isspace() for c in url)
    except ValueError:
        valid = False
    if not valid:
        # No value in the text: a URL can hold a password.
        raise ActionError("input 'server' must be an https URL; http works for localhost only")
    return url


def check_send(rt: Runtime, cwd: Path) -> None:
    if not rt.env.get("DCE_TOKEN", "").strip():
        raise ActionError("DCE_TOKEN is empty. Add it as a repo secret and pass it in env. A workflow from a fork gets no secrets.")
    if not WORKSPACE_RE.fullmatch(rt.input("workspace")):
        raise ActionError("input 'workspace' must be <org>/<workspace>, for example acme/main")
    server_url(rt)
    if rt.env.get("GITHUB_EVENT_NAME") in ("pull_request", "pull_request_target"):
        raise ActionError("mode: send runs after a merge. Files of a pull request must not replace the production files.")
    target = rt.input("target_dir", "target")
    if not (cwd / target / "manifest.json").is_file():
        raise ActionError(f'{target}/manifest.json not found. Run "dbt docs generate" before this step, or set target_dir.')
    if not (cwd / target / "catalog.json").is_file():
        rt.warning(
            f"{target}/catalog.json not found. DCE then has no column order and no column types from dbt. "
            'Run "dbt docs generate" to write it.'
        )
    if not rt.bool_input("publish", default=True):
        rt.warning("input 'publish' has no effect in send mode")
    if rt.input("eval_tags"):
        rt.warning("input 'eval_tags' has no effect in send mode")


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
        if mode(rt) == "send" and Version.parse(tag).key < Version.parse(MIN_SEND).key:
            raise ActionError(f"mode: send needs {TAG_PREFIX}{MIN_SEND} or later")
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
    if mode(rt) == "send":
        check_send(rt, Path.cwd())
        install(rt)
        rt.set_output("need_uv", "false")
        return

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


def send(rt: Runtime) -> None:
    """Send the dbt files, then start a build and follow it when the workspace is ready."""
    workspace = rt.input("workspace", required=True)
    sender = Sender(bin=rt.input("bin", required=True), server=server_url(rt), workspace=workspace)
    org, slug = workspace.split("/")
    home = f"{sender.server}/{org}/w/{slug}"

    with group("dce workspace dbt put"):
        sent = sender.put(rt.input("target_dir", "target"))
    files = ", ".join(f"`{f['name']}` ({f['bytes']} bytes)" for f in sent["files"])
    summary = f"## dce send\n\n- Workspace: `{workspace}`\n- Commit: `{sent['git_sha'] or '(none)'}`\n- Files: {files}\n"
    if not sent["can_build"]:
        url = f"{home}/setup"
        rt.notice(f"DCE has the files. The first build starts when the setup is ready: {url}")
        rt.summary(f"{summary}- Setup: {url}")
        return

    with group("dce context build"):
        job_id = sender.start()
    url = f"{home}/context?tab=builds&job={job_id}"
    # Before the watch, so that a failed build has the link too.
    rt.set_output("job_id", job_id)
    rt.set_output("build_url", url)
    rt.summary(f"{summary}- Build: [{job_id}]({url})")
    with group("dce job watch"):
        sender.watch(job_id)


def run(rt: Runtime) -> None:
    if mode(rt) == "send":
        send(rt)
        return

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
