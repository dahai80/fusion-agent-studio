import hashlib
import json
import os
import re
import subprocess
import sys
import tomllib
import urllib.request
from pathlib import Path
from urllib.error import HTTPError

PIN = ".github/maintenance.json"
FORMULA = "packaging/homebrew/fusion-agent-studio.rb"
CONTROLS = [
    ".github/workflows/ci.yml",
    ".github/workflows/publish.yml",
    "ci/maintenance.py",
    "ci/test_maintenance.py",
    "ci/test_formula.py",
    "packaging/homebrew/check_formula.py",
]
MAIN = "refs/remotes/origin/main"


def require(ok, message):
    if not ok:
        raise SystemExit(message)


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def version(ref):
    value = tomllib.loads(git("show", f"{ref}:pyproject.toml"))["project"]["version"]
    require(re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", value), "invalid version")
    return value


def candidate(branch):
    pin = json.loads(git("show", f"{MAIN}:{PIN}"))
    new = version("HEAD")
    old = version(MAIN)
    require(new == pin["version"] and branch == f"maintenance/v{new}", "wrong maintenance target")
    prefix, patch = old.rsplit(".", 1)
    require(
        new.startswith(prefix + ".") and int(new.split(".")[-1]) > int(patch), "not a later patch"
    )
    base = git("rev-parse", f"refs/tags/v{old}^{{commit}}")
    require(base == pin["base"] == git("rev-parse", "HEAD^1"), "unexpected maintenance base")
    require(git("rev-parse", "HEAD^{tree}") == pin["tree"], "tree not approved on main")
    require(
        not git("diff", "--name-only", MAIN, "HEAD", "--", FORMULA, *CONTROLS),
        "release controls or formula changed",
    )
    project = git("show", f"{base}:pyproject.toml")
    require(
        project.replace(f'version = "{old}"', f'version = "{new}"', 1)
        == git("show", "HEAD:pyproject.toml"),
        "unexpected metadata changes",
    )
    print(f"approved tree {pin['tree']} base {base} target {new}")
    return old


def api(path):
    return json.loads(
        subprocess.check_output(["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}"])
    )


def evidence(branch, sha):
    # The commit association endpoint can omit closed PRs outside the default branch.
    prs = api(f"pulls?state=closed&base={branch}&per_page=100")
    matches = [
        p
        for p in prs
        if p["merged_at"]
        and p["merge_commit_sha"] == sha
        and p["base"]["ref"] == branch
        and p["head"]["repo"]
        and p["head"]["repo"]["full_name"] == os.environ["GITHUB_REPOSITORY"]
    ]
    require(len(matches) == 1, "missing merged same-repository maintenance PR")
    head = matches[0]["head"]["sha"]
    require(
        api(f"git/commits/{head}")["tree"]["sha"] == git("rev-parse", "HEAD^{tree}"),
        "PR tree mismatch",
    )
    for event, commit in [("pull_request", head), ("push", sha)]:
        runs = api(f"actions/workflows/ci.yml/runs?event={event}&head_sha={commit}")[
            "workflow_runs"
        ]
        runs = [
            r
            for r in runs
            if r["event"] == event
            and r["head_sha"] == commit
            and r["head_repository"]["full_name"] == os.environ["GITHUB_REPOSITORY"]
            and r["head_branch"] == (branch if event == "push" else matches[0]["head"]["ref"])
        ]
        require(runs and runs[0]["conclusion"] == "success", f"missing successful {event} CI")
        run = runs[0]["id"]
        jobs = api(f"actions/runs/{run}/jobs?per_page=100")["jobs"]
        passed = {
            j["name"]: {s["name"] for s in j["steps"] if s["conclusion"] == "success"}
            for j in jobs
            if j["conclusion"] == "success"
        }
        required = {
            "changes": set(),
            "test (0)": {"Lint (ruff)", "Sharded unit tests"},
            "test (1)": {"Sharded unit tests"},
            "test (2)": {"Sharded unit tests"},
            "proof": {f"Proof {i}" for i in range(1, 14)},
            "web": {"Typecheck", "Component tests", "Build", "Dist freshness guard"},
            "e2e": {"E2E (stubbed LLM, real daemon + browser)"},
            "formula": {"Test release gates", "Check formula freshness"},
        }
        if event == "pull_request":
            # GitHub can return pull_requests=[] after merge; bind via the executed CI step.
            required["formula"].add(f"Maintenance PR {matches[0]['number']}")
        for job, steps in required.items():
            require(job in passed, f"missing {job} in CI {run}")
            done = {s.split(" — ", 1)[0] for s in passed[job]}
            require(steps <= done, f"incomplete {job} in CI {run}: {sorted(steps - done)}")
        print(f"verified {event} CI {run} on {commit}")


def metadata(value):
    url = f"https://pypi.org/pypi/fusion-agent-studio/{value}/json"
    with urllib.request.urlopen(url, timeout=30) as response:
        require(response.status == 200 and response.url == url, "unexpected PyPI response")
        return json.load(response)


def vacant(value):
    try:
        metadata(value)
    except HTTPError as error:
        if (
            error.code != 404
            or error.url != f"https://pypi.org/pypi/fusion-agent-studio/{value}/json"
        ):
            raise
        print(f"PyPI {value}: vacant")
        return
    raise SystemExit(f"PyPI {value} occupied; do not reuse")


def verify(value):
    files = metadata(value)["urls"]
    expected = {
        f"fusion_agent_studio-{value}{suffix}" for suffix in (".tar.gz", "-py3-none-any.whl")
    }
    require(
        len(files) == 2 and {f["filename"] for f in files} == expected, "unexpected PyPI inventory"
    )
    require({p.name for p in Path("dist").iterdir()} == expected, "unexpected build inventory")
    for item in files:
        name = item["filename"]
        require(
            item["yanked"] is False
            and item["url"].startswith("https://files.pythonhosted.org/packages/")
            and item["url"].endswith("/" + name),
            "invalid PyPI file",
        )
        artifact = Path("dist", name)
        digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
        with urllib.request.urlopen(item["url"], timeout=60) as response:
            data = response.read(artifact.stat().st_size + 1)
            require(
                response.status == 200 and hashlib.sha256(data).hexdigest() == digest,
                f"download mismatch: {name}",
            )
        require(digest == item["digests"]["sha256"], f"PyPI digest mismatch: {name}")
        print(f"verified {name} {digest}")


def keep_resources(previous, current):
    from collections import Counter

    pattern = r'^ +resource "([^"]+)" do'
    missing = Counter(re.findall(pattern, previous, re.M)) - Counter(
        re.findall(pattern, current, re.M)
    )
    require(not missing, f"removed formula resources: {sorted(missing)}")


def published(value, tree):
    tag = f"refs/tags/v{value}"
    sha = git("rev-parse", f"{tag}^{{commit}}")
    require(git("rev-parse", f"{tag}^{{tree}}") == tree, "published tree differs from pin")
    runs = api(f"actions/workflows/publish.yml/runs?event=release&head_sha={sha}")["workflow_runs"]
    matches = [r for r in runs if r["head_sha"] == sha and r["head_branch"] == f"v{value}"]
    require(matches and matches[0]["conclusion"] == "success", "release workflow not successful")
    jobs = api(f"actions/runs/{matches[0]['id']}/jobs?per_page=100")["jobs"]
    require(
        {"publish", "verify"} <= {j["name"] for j in jobs if j["conclusion"] == "success"},
        "missing distribution verification",
    )


def formula():
    base = os.getenv("GITHUB_BASE_REF") or os.environ["GITHUB_REF_NAME"]
    args = [sys.executable, "-I", "packaging/homebrew/check_formula.py"]
    if base.startswith("maintenance/"):
        if os.environ["GITHUB_EVENT_NAME"] == "pull_request":
            pr = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())["pull_request"]
            require(
                pr["head"]["repo"]["full_name"] == os.environ["GITHUB_REPOSITORY"], "foreign PR"
            )
        args.extend(["--expected-version", candidate(base)])
    elif base == "main" and os.getenv("GITHUB_BASE_REF"):
        if version("HEAD") == version(MAIN):
            keep_resources(git("show", f"{MAIN}:{FORMULA}"), Path(FORMULA).read_text())
            if git("ls-tree", MAIN, "--", PIN):
                require(Path(PIN).is_file(), "cannot retire pin without a verified refresh")
        elif git("ls-tree", MAIN, "--", PIN):
            pin = json.loads(git("show", f"{MAIN}:{PIN}"))
            require(version("HEAD") == pin["version"] and not Path(PIN).exists(), "invalid refresh")
            published(pin["version"], pin["tree"])
            args.extend(["--refresh", version("HEAD"), "--check"])
    subprocess.run(args, check=True)


if __name__ == "__main__":
    (command,) = sys.argv[1:]
    value = version("HEAD")
    if command == "formula":
        formula()
    elif command == "release":
        branch = f"maintenance/v{value}"
        sha = git("rev-parse", "HEAD")
        require(
            os.environ["GITHUB_REF"] == f"refs/tags/v{value}"
            and sha
            == os.environ["GITHUB_SHA"]
            == git("rev-parse", f"refs/tags/v{value}^{{commit}}")
            == git("rev-parse", f"refs/remotes/origin/{branch}"),
            "wrong release ref",
        )
        candidate(branch)
        evidence(branch, sha)
        vacant(value)
    elif command == "verify":
        verify(value)
    else:
        raise SystemExit("unknown command")
