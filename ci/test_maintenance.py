import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

CI = Path(__file__).resolve().parent
sys.path.insert(0, str(CI))
import maintenance as gate  # noqa: E402


class Maintenance(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(tmp.name)

    def test_only_pinned_tree(self):
        def git(*args):
            return subprocess.check_output(
                ["git", "-c", "user.name=CI", "-c", "user.email=ci@example.org", *args], text=True
            ).strip()

        git("init", "-q")
        project = Path("pyproject.toml")
        project.write_text('[project]\nversion = "1.2.3"\n')
        for file in gate.CONTROLS + [gate.FORMULA]:
            Path(file).parent.mkdir(parents=True, exist_ok=True)
            Path(file).write_text("fixed")
        git("add", ".")
        git("commit", "-qm", "base")
        git("tag", "v1.2.3")
        base = git("rev-parse", "HEAD")
        project.write_text('[project]\nversion = "1.2.4"\n')
        git("commit", "-qam", "candidate")
        tree = git("rev-parse", "HEAD^{tree}")
        git("switch", "-qc", "control", base)
        Path(gate.PIN).write_text(json.dumps(dict(base=base, tree=tree, version="1.2.4")))
        git("add", gate.PIN)
        git("commit", "-qm", "pin")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        git("switch", "-q", "-")
        self.assertEqual(gate.candidate("maintenance/v1.2.4"), "1.2.3")
        with self.assertRaises(SystemExit):
            gate.candidate("maintenance/v1.2.5")
        Path("extra").touch()
        git("add", "extra")
        git("commit", "--amend", "-qm", "unexpected")
        with self.assertRaises(SystemExit):
            gate.candidate("maintenance/v1.2.4")

    def test_merged_pr_with_empty_run_links_still_requires_real_checks(self):
        repo = {"full_name": "org/project"}
        branch = "maintenance/v1.2.4"
        pr = dict(
            number=12,
            merged_at="today",
            merge_commit_sha="merge",
            base=dict(ref=branch),
            head=dict(sha="topic", ref="backport", repo=repo),
        )
        steps = {
            "changes": [],
            "test (0)": ["Sharded unit tests", "Lint (ruff)"],
            "test (1)": ["Sharded unit tests"],
            "test (2)": ["Sharded unit tests"],
            "proof": [f"Proof {i} — test" for i in range(1, 14)],
            "web": ["Typecheck", "Component tests", "Build", "Dist freshness guard"],
            "e2e": ["E2E (stubbed LLM, real daemon + browser)"],
            "formula": ["Check formula freshness", "Test release gates", "Maintenance PR 12"],
        }
        jobs = [
            dict(
                name=name,
                conclusion="success",
                steps=[dict(name=s, conclusion="success") for s in names],
            )
            for name, names in steps.items()
        ]
        runs = [
            dict(
                id=1,
                event="pull_request",
                head_sha="topic",
                head_branch="backport",
                pull_requests=[],
                head_repository=repo,
                conclusion="success",
            ),
            dict(
                id=2,
                event="push",
                head_sha="merge",
                head_branch=branch,
                pull_requests=[],
                head_repository=repo,
                conclusion="success",
            ),
        ]

        def api(path):
            if "pulls" in path:
                return [pr]
            if path.startswith("git/"):
                return {"tree": {"sha": "approved"}}
            if "jobs" in path:
                return {"jobs": jobs}
            return {"workflow_runs": runs}

        with (
            patch.dict(os.environ, GITHUB_REPOSITORY="org/project"),
            patch.object(gate, "git", return_value="approved"),
            patch.object(gate, "api", side_effect=api),
        ):
            gate.evidence(branch, "merge")
            for job in jobs:
                for step in job["steps"]:
                    step["conclusion"] = "skipped"
                    with self.subTest(step=step["name"]), self.assertRaises(SystemExit):
                        gate.evidence(branch, "merge")
                    step["conclusion"] = "success"
            for row, key, value in [
                (pr, "merged_at", None),
                (pr, "number", 14),
                (runs[0], "head_sha", "other"),
                (runs[1], "conclusion", "failure"),
                (runs[1], "head_branch", "main"),
            ]:
                with patch.dict(row, {key: value}), self.assertRaises(SystemExit):
                    gate.evidence(branch, "merge")

    def test_main_cannot_drop_a_resource(self):
        base = '  resource "a" do\n  end\n  resource "b" do\n  end'
        with self.assertRaises(SystemExit):
            gate.keep_resources(base, base.split('  resource "b"')[0])
        gate.keep_resources(base, base)

    def test_refresh_requires_verified_upload(self):
        run = dict(id=10, head_sha="release", head_branch="v1.2.4", conclusion="success")
        jobs = [dict(name=k, conclusion="success") for k in ["publish", "verify"]]

        def api(path):
            if "jobs" in path:
                return {"jobs": jobs}
            return {"workflow_runs": [run]}

        with (
            patch.object(
                gate, "git", side_effect=lambda *a: "tree" if "tree" in a[-1] else "release"
            ),
            patch.object(gate, "api", side_effect=api),
        ):
            gate.published("1.2.4", "tree")
            jobs[-1]["conclusion"] = "skipped"
            with self.assertRaises(SystemExit):
                gate.published("1.2.4", "tree")

    def test_only_404_free(self):
        url = "https://pypi.org/pypi/fusion-agent-studio/1.2.4/json"
        with patch.object(gate, "metadata", side_effect=HTTPError("other", 404, "", {}, None)):
            with self.assertRaises(HTTPError):
                gate.vacant("1.2.4")
        for code in (403, 429, 500, 404):
            with patch.object(gate, "metadata", side_effect=HTTPError(url, code, "", {}, None)):
                if code == 404:
                    gate.vacant("1.2.4")
                else:
                    with self.assertRaises(HTTPError):
                        gate.vacant("1.2.4")
        with patch.object(gate, "metadata", return_value={}):
            with self.assertRaises(SystemExit):
                gate.vacant("1.2.4")

    def test_distribution(self):
        Path("dist").mkdir()
        files = []
        for suffix in (".tar.gz", "-py3-none-any.whl"):
            name = "fusion_agent_studio-1.2.4" + suffix
            Path("dist", name).write_bytes(b"good")
            files.append(
                dict(
                    filename=name,
                    url="https://files.pythonhosted.org/packages/a/" + name,
                    digests=dict(sha256=hashlib.sha256(b"good").hexdigest()),
                    yanked=False,
                )
            )
        with (
            patch.object(gate, "metadata", return_value={"urls": files}),
            patch.object(gate.urllib.request, "urlopen") as fetch,
        ):
            response = fetch.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b"corrupt"
            with self.assertRaises(SystemExit):
                gate.verify("1.2.4")
            response.read.return_value = b"good"
            gate.verify("1.2.4")
            files[0]["yanked"] = True
            with self.assertRaises(SystemExit):
                gate.verify("1.2.4")
            files[0]["yanked"] = False
            Path("dist", name).write_bytes(b"bad")
            with self.assertRaises(SystemExit):
                gate.verify("1.2.4")
            Path("dist", name).write_bytes(b"good")
            files.pop()
            with self.assertRaises(SystemExit):
                gate.verify("1.2.4")


if __name__ == "__main__":
    unittest.main()
