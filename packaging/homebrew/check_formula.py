# Issue #768: verify the generated Homebrew formula against PyPI.
from __future__ import annotations

import argparse
import json
import re
import subprocess
import time
import tomllib
import urllib.request
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FORMULA_PATH = "packaging/homebrew/fusion-agent-studio.rb"
FORMULA = ROOT / FORMULA_PATH
PYPROJECT = ROOT / "pyproject.toml"
PROJECT = "fusion-agent-studio"
VERSION = r"[0-9]+\.[0-9]+\.[0-9]+"
SHA = r"[0-9a-f]{64}"
URL = r"https://files\.pythonhosted\.org/packages/[0-9a-f]{2}/[0-9a-f]{2}/[0-9a-f]{60}/[a-zA-Z0-9._+!-]+"


def pin_pattern(indent):
    return rf'{indent}url "({URL})"\r?\n{indent}sha256 "({SHA})"(?=\r?$)'


ROOT_PIN = re.compile("^" + pin_pattern("  "), re.M)
RESOURCE = re.compile(
    r'^( +)resource "([a-zA-Z0-9_-]+)" do\r?\n'
    + pin_pattern(r"\1  ") + r'\r?\n\1end(?=\r?$)', re.M
)
HEADER = re.compile(rf'^# Generated from PyPI ({VERSION}) dependency resolution by gen_formula\.py;(?=\r?$)', re.M)


@cache
def pypi_files(name, version):
    endpoint = f"https://pypi.org/pypi/{name}/{version}/json"
    for attempt in range(4):
        try:
            with urllib.request.urlopen(endpoint, timeout=30) as response:
                return json.load(response)["urls"]
        except OSError as exc:
            if attempt == 3:
                raise ValueError(f"PyPI fetch failed for {name} {version}: {exc}") from exc
            time.sleep(1.5 * (attempt + 1))


def sdist(version):
    filename = f"fusion_agent_studio-{version}.tar.gz"
    files = [f for f in pypi_files(PROJECT, version) if f["filename"] == filename]
    if len(files) != 1 or files[0]["packagetype"] != "sdist" or files[0]["yanked"] is not False:
        raise ValueError(f"no unique non-yanked PyPI sdist for {PROJECT} {version}")
    url, sha = files[0]["url"], files[0]["digests"]["sha256"]
    if not re.fullmatch(URL, url) or url.rsplit("/", 1)[-1] != filename or not re.fullmatch(SHA, sha):
        raise ValueError(f"malformed PyPI sdist metadata for {PROJECT} {version}")
    return url, sha


def normalized(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def verify(text, expected):
    roots = list(ROOT_PIN.finditer(text))
    headers = list(HEADER.finditer(text))
    resources = list(RESOURCE.finditer(text))
    if (
        len(roots) != 1 or len(headers) != 1 or not resources
        or any(resource.start() < roots[0].end() for resource in resources)
        or len(re.findall(r'^\s*(?:url|sha256)\b', text, re.M)) != 2 * (1 + len(resources))
        or len(re.findall(r'^\s*resource\b', text, re.M)) != len(resources)
    ):
        raise ValueError("malformed formula root or resource pins")
    version = headers[0][1]
    if expected is not None and version != expected:
        raise ValueError(f"formula version {version} != expected version {expected}")
    if roots[0].groups() != sdist(version):
        raise ValueError(f"root URL or SHA256 does not match PyPI for {PROJECT} {version}")
    for resource in resources:
        _, name, url, sha = resource.groups()
        filename = url.rsplit("/", 1)[-1]
        wheel = re.fullmatch(r"([\w.]+)-([\w.+!]+)(?:-\d[\w]*)?-(?:[\w.]+-){2}[\w.]+\.whl", filename)
        if not wheel or normalized(wheel[1]) != normalized(name):
            raise ValueError(f"malformed or mismatched wheel for resource {name}: {filename}")
        if not any(
            f["filename"] == filename and f["url"] == url and f["digests"]["sha256"] == sha
            and f["yanked"] is False and f["packagetype"] == "bdist_wheel"
            for f in pypi_files(normalized(name), wheel[2])
        ):
            raise ValueError(f"resource {name}: no exact non-yanked PyPI pin for {filename}")
    return version, len(resources) + 1


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--expected-version", help="prior formula version authorized by the maintenance gate")
    mode.add_argument("--refresh", metavar="VERSION")
    parser.add_argument("--check", action="store_true", help="compare refresh against origin/main without writes")
    args = parser.parse_args()
    if args.check and args.refresh is None:
        parser.error("--check requires --refresh")
    pypi_files.cache_clear()
    try:
        text = FORMULA.read_bytes().decode()
        project = tomllib.loads(PYPROJECT.read_text())["project"]["version"]
        if args.refresh is None:
            version, pins = verify(text, args.expected_version or project)
        else:
            version = args.refresh
            if version != project or not re.fullmatch(VERSION, version):
                raise ValueError(f"refresh version {version!r} must match the bumped pyproject version {project}")
            source = subprocess.check_output([
                "git", "-C", str(ROOT), "show", f"origin/main:{FORMULA_PATH}",
            ]).decode() if args.check else text
            prior, pins = verify(source, None)
            old, new = [tuple(map(int, v.split("."))) for v in (prior, version)]
            if old[:2] != new[:2] or old >= new:
                raise ValueError(f"refresh requires a newer patch version, got {prior} -> {version}")
            url, sha = sdist(version)
            root = ROOT_PIN.search(source)
            header = HEADER.search(source)
            updated = source
            for match, group, value in sorted(
                [(root, 1, url), (root, 2, sha), (header, 1, version)],
                key=lambda edit: edit[0].start(edit[1]), reverse=True,
            ):
                start, end = match.span(group)
                updated = updated[:start] + value + updated[end:]
            if args.check:
                if text != updated:
                    raise ValueError("formula differs from the exact refresh of origin/main")
            else:
                FORMULA.write_bytes(updated.encode())
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"ERROR: formula verification failed: {exc}\n")
    print(f"formula OK: version {version}, {pins} pinned files verified against PyPI")


if __name__ == "__main__":
    main()
