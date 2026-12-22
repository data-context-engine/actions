import contextlib
import hashlib
import io
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dce_actions.dce import Dce, conn_file, diff_summary, needs_uv, resolve_config, run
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
