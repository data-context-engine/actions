import contextlib
import hashlib
import io
import json
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dce_actions.dce import Dce, conn_file, diff_summary, install, needs_uv, resolve_config, run, setup
from dce_actions.installer import ReleaseInstaller
from dce_actions.runtime import ActionError, Runtime


def tarball(name: str, data: bytes) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo(name)
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class ResolvePrefixedTest(unittest.TestCase):
    PAGES = [
        [
            {"tag_name": "v0.0.32"},
            {"tag_name": "dce-v0.1.9"},
            {"tag_name": "dce-v0.2.0-beta", "prerelease": True},
        ],
        [
            {"tag_name": "dce-v0.1.10"},
            {"tag_name": "dce-v0.3.0", "draft": True},
        ],
        [],
    ]

    def installer(self):
        http = mock.Mock()
        http.json.side_effect = lambda method, url, headers: self.PAGES[int(url.rsplit("page=", 1)[1]) - 1]
        return ReleaseInstaller("o/r", "dce", http=http), http

    def urls(self, http):
        return [c.args[1] for c in http.json.call_args_list]

    def test_latest_and_major_read_every_page(self):
        for version in ("latest", "", "v0"):
            inst, http = self.installer()
            self.assertEqual(inst.resolve_prefixed(version, "dce-v"), "dce-v0.1.10")
            urls = self.urls(http)
            self.assertEqual(len(urls), 3)
            self.assertTrue(all("/releases?per_page=100&page=" in u for u in urls))
            self.assertFalse(any(u.endswith("/releases/latest") for u in urls))

    def test_exact_needs_no_request(self):
        for version in ("0.1.9", "dce-v0.1.9"):
            inst, http = self.installer()
            self.assertEqual(inst.resolve_prefixed(version, "dce-v"), "dce-v0.1.9")
            http.json.assert_not_called()

    def test_no_match(self):
        inst, _ = self.installer()
        with self.assertRaisesRegex(ActionError, "no release"):
            inst.resolve_prefixed("v1", "dce-v")

    def test_bad_version(self):
        for version in ("main", "v0.0.32", "mcpq-v0.1.0"):
            inst, http = self.installer()
            with self.assertRaises(ActionError):
                inst.resolve_prefixed(version, "dce-v")
            http.json.assert_not_called()


class InstallerTest(unittest.TestCase):
    def installer(self, http=None):
        return ReleaseInstaller("o/r", "dce", http=http or mock.Mock())

    def test_install(self):
        archive = tarball("dce", b"#!/bin/sh\n")
        inst = self.installer()
        asset = inst.asset()
        self.assertTrue(asset.startswith("dce_"))
        sums = f"{hashlib.sha256(archive).hexdigest()}  {asset}\n".encode()
        inst.http.request.side_effect = lambda method, url: archive if url.endswith(asset) else sums
        with tempfile.TemporaryDirectory() as d:
            target = inst.install("dce-v0.1.0", Path(d))
            self.assertEqual(target.read_bytes(), b"#!/bin/sh\n")
            self.assertTrue(target.stat().st_mode & 0o100)
        self.assertIn("/releases/download/dce-v0.1.0/", inst.http.request.call_args_list[0].args[1])

    def test_extract_missing_member(self):
        with self.assertRaisesRegex(ActionError, "no dce"):
            ReleaseInstaller.extract(tarball("README", b"x"), "dce", is_zip=False)


class ConfigTest(unittest.TestCase):
    def test_resolve_config(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.assertEqual(resolve_config("", root), "")
            (root / "mcpq.yaml").write_text("x")
            self.assertEqual(resolve_config("", root), "")
            (root / "dce").mkdir()
            (root / "dce/dce.yaml").write_text("x")
            self.assertEqual(resolve_config("", root), "dce/dce.yaml")
            (root / "dce.yaml").write_text("x")
            self.assertEqual(resolve_config("", root), "dce.yaml")
            self.assertEqual(resolve_config("other.yaml", root), "other.yaml")

    def test_needs_uv(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "dce.yaml"
            cfg.write_text("sources:\n  dbt:\n    generate:\n      dbt_core: 1.9.0\n")
            self.assertTrue(needs_uv(cfg, []))
            self.assertTrue(needs_uv(cfg, ["curated", "dbt"]))
            self.assertFalse(needs_uv(cfg, ["curated"]))
            cfg.write_text("sources:\n  curated: {}\n")
            self.assertFalse(needs_uv(cfg, []))
            self.assertFalse(needs_uv(Path(d) / "missing.yaml", []))

    def test_conn_file(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            existing = tmp / "conn.yaml"
            existing.write_text("x")
            self.assertEqual(conn_file(str(existing), tmp), str(existing))
            for content in ("a" * 5000, "type: postgres\nurl: " + "b" * 5000, "type: postgres\nhost: h"):
                path = Path(conn_file(content, tmp))
                self.assertEqual(path.name, "dce-conn.yaml")
                self.assertEqual(path.read_text(), content + "\n")
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)


class DiffTest(unittest.TestCase):
    def test_diff_args(self):
        for config, want in (("", ["dce"]), ("c.yaml", ["dce", "--config", "c.yaml"])):
            with mock.patch("dce_actions.dce.subprocess.run") as run_:
                run_.return_value = mock.Mock(returncode=0, stdout="md", stderr="")
                self.assertEqual(Dce(bin="dce", config=config, conn="x").diff("a"), "md")
                self.assertEqual(run_.call_args.args[0], [*want, "context", "diff", "--format", "md", "current", "a"])
                self.assertEqual(run_.call_args.kwargs["env"]["DCE_CONN"], "x")

    def test_diff_invalid_utf8(self):
        # A value cut inside "→" (e2 86 92) leaves e2 86 before the ellipsis.
        with tempfile.TemporaryDirectory() as d:
            exe = Path(d) / "dce"
            exe.write_text("#!/bin/sh\nprintf 'a \\342\\206... b'\n")
            exe.chmod(0o755)
            self.assertEqual(Dce(bin=str(exe), config="", conn="x").diff("a"), "a �... b")


class RunTest(unittest.TestCase):
    """run calls a fake dce that logs its args, DCE_CONN and ANTHROPIC_API_KEY."""

    def run_action(self, **inputs: str) -> list[str]:
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "log"
            exe = Path(d) / "dce"
            exe.write_text(
                "#!/bin/sh\n"
                f'echo "$* | $DCE_CONN | $ANTHROPIC_API_KEY" >> {log}\n'
                'case "$*" in *"context build"*) echo "artifact .dce/builds/b1" ;; esac\n'
            )
            exe.chmod(0o755)
            env = {"RUNNER_TEMP": d, "INPUT_BIN": str(exe), "INPUT_CONFIG": "dce/dce.yaml", "INPUT_CONN": "/c.yaml"}
            env.update({"INPUT_" + k.upper(): v for k, v in inputs.items()})
            with mock.patch.dict("os.environ"), contextlib.redirect_stdout(io.StringIO()):
                os.environ.pop("ANTHROPIC_API_KEY", None)
                run(Runtime(env))
            return [line.replace(str(exe), "dce") for line in log.read_text().splitlines()]

    def test_publish_and_eval(self):
        calls = self.run_action(source="curated, catalog", eval_tags="smoke", eval_api_key="k")
        self.assertEqual(
            calls,
            [
                "--config dce/dce.yaml context build --yes --source curated,catalog | /c.yaml | ",
                "--config dce/dce.yaml context diff --format md current .dce/builds/b1 | /c.yaml | ",
                "--config dce/dce.yaml context publish --artifact .dce/builds/b1 | /c.yaml | ",
                "--config dce/dce.yaml context validate --stage published | /c.yaml | ",
                "--config dce/dce.yaml eval run --tags smoke | /c.yaml | k",
            ],
        )

    def test_preview_stops_after_diff(self):
        calls = self.run_action(publish="false", eval_tags="smoke")
        self.assertEqual([c.split(" | ")[0] for c in calls], [
            "--config dce/dce.yaml context build --yes",
            "--config dce/dce.yaml context diff --format md current .dce/builds/b1",
        ])


TOKEN = "test-token-value"
REPLY = {"can_build": True, "git_sha": "abc123", "files": [{"name": "manifest.json", "bytes": 2}]}


class SendTest(unittest.TestCase):
    """setup and run in send mode call a fake dce that logs its args, DCE_SERVER and DCE_CONN."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "target").mkdir()
        for name in ("manifest.json", "catalog.json"):
            (self.root / "target" / name).write_text("{}")
        self.log = self.root / "log"
        self.exe = self.root / "fake-dce"
        self.fake()

    def fake(self, reply=REPLY, put="", watch=""):
        """put and watch are shell lines that run before the normal reply."""
        self.exe.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = version ]; then echo "dce 0.3.0"; exit 0; fi\n'
            f'echo "$* | $DCE_SERVER | ${{DCE_CONN-unset}}" >> {self.log}\n'
            'case "$*" in\n'
            f"*'dbt put'*) {put}\n echo '{json.dumps(reply)}' ;;\n"
            """*'context build'*) echo '{"id": "job-1"}' ;;\n"""
            f"*'job watch'*) {watch}\n echo 'build job job-1 succeeded' ;;\n"
            "esac\n"
        )
        self.exe.chmod(0o755)

    def action(self, env=None, **inputs):
        """Run setup, then run, as action.yml does. Return (exit code, output)."""
        environ = {
            "PATH": os.environ["PATH"],
            "RUNNER_TEMP": str(self.root),
            "GITHUB_OUTPUT": str(self.root / "output"),
            "GITHUB_STEP_SUMMARY": str(self.root / "summary"),
            "GITHUB_EVENT_NAME": "push",
            "DCE_TOKEN": TOKEN,
            "DCE_CONN": "type: postgres",
            "INPUT_MODE": "send",
            "INPUT_WORKSPACE": "acme/main",
            "INPUT_BIN": str(self.exe),
        }
        environ.update({"INPUT_" + k.upper(): v for k, v in inputs.items()})
        environ.update(env or {})
        out, code = io.StringIO(), 0
        with mock.patch.dict(os.environ, environ, clear=True), mock.patch.object(Path, "cwd", return_value=self.root):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                try:
                    Runtime().run(setup)
                    os.environ["INPUT_BIN"] = str(self.root / "dce-bin/dce")
                    Runtime().run(run)
                except SystemExit as exc:
                    code = exc.code
        return code, out.getvalue()

    def read(self, name):
        path = self.root / name
        return path.read_text() if path.is_file() else ""

    def calls(self):
        return self.read("log").splitlines()

    def test_send_and_build(self):
        code, out = self.action(server="http://localhost:8080/")
        self.assertEqual(code, 0, out)
        self.assertEqual(
            self.calls(),
            [
                f"{args} -w acme/main | http://localhost:8080 | unset"
                for args in (
                    "workspace dbt put --dir target --json",
                    "context build --publish --detach --json",
                    "job watch job-1",
                )
            ],
        )
        url = "http://localhost:8080/acme/w/main/context?tab=builds&job=job-1"
        self.assertIn("\njob-1\n", self.read("output"))
        self.assertIn(f"\n{url}\n", self.read("output"))
        for part in ("`acme/main`", "`abc123`", "`manifest.json` (2 bytes)", url):
            self.assertIn(part, self.read("summary"))
        self.assertNotIn("::warning::", out)

    def test_not_ready(self):
        self.fake(reply={**REPLY, "can_build": False})
        code, out = self.action(publish="false", eval_tags="smoke")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.calls()), 1)
        url = "https://app.datacontextengine.com/acme/w/main/setup"
        self.assertIn(f"::notice::DCE has the files. The first build starts when the setup is ready: {url}", out)
        self.assertIn(url, self.read("summary"))
        self.assertNotIn("build_url", self.read("output"))
        for name in ("publish", "eval_tags"):
            self.assertIn(f"::warning::input '{name}' has no effect in send mode", out)

    def test_failed_build(self):
        self.fake(watch="echo 'dce: build job job-1 failed: boom' >&2; exit 1")
        code, out = self.action()
        self.assertEqual(code, 1)
        self.assertIn("::error::dce job watch failed: build job job-1 failed: boom", out)
        self.assertNotIn("Check that the CI token", out)
        self.assertIn("job=job-1", self.read("summary"))

    def test_errors(self):
        cases = [
            ({"env": {"DCE_TOKEN": ""}}, "DCE_TOKEN is empty"),
            ({"workspace": "main"}, "must be <org>/<workspace>"),
            ({"workspace": "acme/main; id"}, "must be <org>/<workspace>"),
            ({"server": "http://dce.example.com"}, "must be an https URL"),
            ({"server": "http://localhost@dce.example.com"}, "must be an https URL"),
            ({"target_dir": "none"}, "none/manifest.json not found"),
            ({"env": {"GITHUB_EVENT_NAME": "pull_request"}}, "mode: send runs after a merge"),
            ({"env": {"GITHUB_EVENT_NAME": "pull_request_target"}}, "mode: send runs after a merge"),
            ({"mode": "sent"}, "must be publish or send"),
        ]
        for inputs, want in cases:
            with self.subTest(want=want, inputs=inputs):
                code, out = self.action(**inputs)
                self.assertEqual(code, 1)
                self.assertIn(want, out)
                self.assertEqual(self.calls(), [])

    def test_rejected_token(self):
        echo = 'echo "log $DCE_TOKEN" >&2; '
        for message in ("unauthorized: bad token $DCE_TOKEN", "forbidden: no", "not_found: no", "workspace acme/main not found"):
            body = '{\\"error\\":{\\"message\\":\\"' + message + '\\"}}'
            for step, script in (
                ("put", {"put": echo + f'echo "{body}" >&2; exit 1'}),
                ("watch", {"watch": echo + f'echo "dce: {message}" >&2; exit 1'}),
            ):
                with self.subTest(step=step, message=message):
                    self.fake(**script)
                    code, out = self.action()
                    self.assertEqual(code, 1)
                    self.assertIn(message.split(":")[0], out)
                    self.assertIn("Check that the CI token is for acme/main and is not expired or revoked.", out)
                    for text in (out, self.read("summary"), self.read("output")):
                        self.assertNotIn(TOKEN, text)

    def test_token_in_reply(self):
        self.fake(reply={**REPLY, "git_sha": TOKEN})
        code, out = self.action()
        self.assertEqual(code, 0, out)
        self.assertNotIn(TOKEN, out + self.read("summary"))

    def test_no_catalog(self):
        (self.root / "target/catalog.json").unlink()
        code, out = self.action()
        self.assertEqual(code, 0, out)
        self.assertIn("::warning::target/catalog.json not found", out)
        self.assertEqual(len(self.calls()), 3)

    def test_min_version(self):
        def installed(version):
            env = {"RUNNER_TEMP": str(self.root), "INPUT_MODE": "send", "INPUT_VERSION": version}
            with mock.patch.object(ReleaseInstaller, "install", return_value=self.exe) as download:
                with contextlib.redirect_stdout(io.StringIO()):
                    install(Runtime(env))
            return download.called

        with self.assertRaisesRegex(ActionError, "mode: send needs dce-v0.3.0 or later"):
            installed("0.2.0")
        self.assertTrue(installed("0.3.0"))
        # A bin input has no version check.
        code, out = self.action(version="0.2.0")
        self.assertEqual(code, 0, out)


class SetupTest(unittest.TestCase):
    def test_publish_needs_conn(self):
        with self.assertRaisesRegex(ActionError, "DCE_CONN"):
            setup(Runtime({}))


class DiffSummaryTest(unittest.TestCase):
    def test_small_diff_is_whole(self):
        self.assertEqual(diff_summary("# DCE diff\n\n_No changes._\n"), "## dce diff\n\n# DCE diff\n\n_No changes._\n")

    def test_large_diff_is_cut_at_a_line_end(self):
        diff = "".join(f"- − `lineage:é{i}`\n" for i in range(5000))
        out = diff_summary(diff, limit=4096)
        self.assertLessEqual(len(out.encode("utf-8")), 4096)
        self.assertTrue(out.startswith("## dce diff\n\n- − `lineage:é0`\n"))
        body, note = out.split("\n\n_Truncated:")
        self.assertTrue(body.endswith("`"))
        self.assertIn("The step summary shows the first 4 KB.", note)
