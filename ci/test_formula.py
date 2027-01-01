import contextlib
import importlib.util
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "check_formula", ROOT / "packaging/homebrew/check_formula.py"
)
checker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(checker)


class FormulaTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.formula = Path(temp.name) / "formula.rb"
        self.project = Path(temp.name) / "pyproject.toml"
        self.project.write_text('[project]\nversion = "0.19.33"\n')
        prefix = "https://files.pythonhosted.org/packages/aa/bb/" + "c" * 60 + "/"
        self.old_url = prefix + "fusion_agent_studio-0.19.32.tar.gz"
        self.new_url = prefix + "fusion_agent_studio-0.19.33.tar.gz"
        self.dep_url = prefix + "some_dep-1.2.3-py3-none-any.whl"
        self.resource = (
            f'  resource "some-dep" do\n    url "{self.dep_url}"\n'
            f'    sha256 "{"d" * 64}"\n  end\n'
        )
        self.base = (
            '# Generated from PyPI 0.19.32 dependency resolution by gen_formula.py;\n'
            'class FusionAgentStudio < Formula\n'
            f'  url "{self.old_url}"\n  sha256 "{"a" * 64}"\n'
            + self.resource + 'end\n'
        )
        self.updated = self.base.replace("0.19.32", "0.19.33").replace("a" * 64, "b" * 64)
        self.formula.write_text(self.base)
        self.yanked = None
        self.endpoint_names = {
            "0.19.32": self.old_url, "0.19.33": self.new_url, "1.2.3": self.dep_url,
        }
        for fixture in (
            patch.object(checker, "FORMULA", self.formula),
            patch.object(checker, "PYPROJECT", self.project),
            patch.object(checker.urllib.request, "urlopen", side_effect=self.pypi),
        ):
            fixture.start()
            self.addCleanup(fixture.stop)

    def pypi(self, url, timeout):
        version = url.split("/")[-2]
        artifact = self.endpoint_names[version]
        return io.StringIO(json.dumps({"urls": [{
            "filename": artifact.rsplit("/", 1)[1], "url": artifact,
            "packagetype": "bdist_wheel" if version == "1.2.3" else "sdist",
            "digests": {"sha256": {"0.19.32": "a", "0.19.33": "b", "1.2.3": "d"}[version] * 64},
            "yanked": version == self.yanked,
        }]}))

    def run_checker(self, *args):
        with patch.object(sys, "argv", ["check_formula.py", *args]):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                try:
                    return checker.main() or 0
                except SystemExit as exc:
                    return exc.code

    def test_default_is_strict_and_prior_pin_requires_override(self):
        self.assertEqual(self.run_checker(), 1)
        self.assertEqual(self.run_checker("--expected-version", "0.19.32"), 0)
        self.formula.write_text(self.updated)
        self.assertEqual(self.run_checker(), 0)

    def test_rejects_yanked_or_non_exact_or_malformed_pin(self):
        self.project.write_text('[project]\nversion = "0.19.32"\n')
        self.yanked = "1.2.3"
        self.assertEqual(self.run_checker(), 1)
        self.yanked = None
        for bad in (
            self.resource.replace("/aa/bb/", "/aa/ff/"),
            re.sub(r'    sha256 .*\n', '', self.resource),
            self.resource.replace('"some-dep"', '"wrong-dep"'),
            self.resource.replace("d" * 64, "e" * 64),
        ):
            with self.subTest(bad=bad):
                self.formula.write_text(self.base.replace(self.resource, bad))
                self.assertEqual(self.run_checker(), 1)

    def test_refresh_preserves_resources_and_requires_bumped_project(self):
        self.formula.write_bytes(self.base.replace("\n", "\r\n").encode())
        self.assertEqual(self.run_checker("--refresh", "0.19.34"), 1)
        self.assertEqual(self.formula.read_bytes(), self.base.replace("\n", "\r\n").encode())
        self.yanked = "0.19.33"
        self.assertEqual(self.run_checker("--refresh", "0.19.33"), 1)
        self.assertEqual(self.formula.read_bytes(), self.base.replace("\n", "\r\n").encode())
        self.yanked = None
        self.assertEqual(self.run_checker("--refresh", "0.19.33"), 0)
        self.assertEqual(self.formula.read_bytes(), self.updated.replace("\n", "\r\n").encode())

    def test_refresh_check_requires_exact_base_derived_bytes_and_checks_pins(self):
        with patch("subprocess.check_output", return_value=self.base.encode()) as git:
            for text, yanked, result in (
                (self.updated, None, 0),
                (self.updated.replace(self.resource, ""), None, 1),
                (self.updated, "1.2.3", 1),
            ):
                self.formula.write_text(text)
                self.yanked = yanked
                self.assertEqual(self.run_checker("--refresh", "0.19.33", "--check"), result)
                self.assertEqual(self.formula.read_bytes(), text.encode())
            git.assert_called_with([
                "git", "-C", str(ROOT), "show", "origin/main:packaging/homebrew/fusion-agent-studio.rb",
            ])


if __name__ == "__main__":
    unittest.main()
