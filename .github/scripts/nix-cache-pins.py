#!/usr/bin/env python3
"""Publish the store-path hashes that the public Nix cache prune must keep.

The output is one JSON file with only a format version, a timestamp and sorted
store-path hashes. It never contains a repository name, path or URL.
"""

from __future__ import annotations

import base64
import collections
import concurrent.futures
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

API_URL = "https://api.github.com"
FORMAT_VERSION = 1
ARTIFACT_FILE = "pins.json"
STORE_HASH_RE = re.compile(r"^[0-9a-z]{32}$")
STORE_PATH_RE = re.compile(r"^/nix/store/([0-9a-z]{32})-[^/]+$")
REV_RE = re.compile(r"^[0-9a-f]{40}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
GIT_URL_RE = re.compile(
    r"^(?:ssh://git@|https?://(?:[^/@]+@)?|git@)github\.com[:/]([^/]+)/(.+?)(?:\.git)?/?$"
)
WORKFLOW_PATH_RE = re.compile(r"^\.github/workflows/[^/]+\.ya?ml$")
VENDORED_PATH_RE = re.compile(r"(?:^|/)(?:repos|vendor|vendored|third_party|third-party|external|subtrees|subtree)(?:/|$)")
NIX_EXPRESSION = """
let
  flake = (builtins.getFlake %s).outputs;
  systems = %s;
  try = e: let r = builtins.tryEval e; in if r.success then r.value else null;
  one = pkgs: n:
    let v = try pkgs.${n}; in
    if builtins.isAttrs v && v ? outPath then try v.outPath else null;
  pathsFor = system:
    let
      pkgs = try (flake.packages.${system} or {});
      names = if builtins.isAttrs pkgs then builtins.attrNames pkgs else [];
      pkgPaths = builtins.filter (x: x != null && builtins.isString x) (map (one pkgs) names);
      shell = try (flake.devShells.${system}.default.inputDerivation.outPath or null);
      shellPaths = if builtins.isString shell then [ shell ] else [];
    in pkgPaths ++ shellPaths;
in builtins.listToAttrs (map (s: { name = s; value = pathsFor s; }) systems)
"""

TOKEN = ""
ORG = ""
SYSTEMS: list[str] = []
GIT_ENV: dict[str, str] = {}
GIT_CONFIG_PATH = ""


class PinError(RuntimeError):
    pass


class HttpError(PinError):
    def __init__(self, status: int, description: str) -> None:
        super().__init__(f"{description} failed with HTTP {status}")
        self.status = status


def env_value(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, "").strip()
    if value:
        return value
    if default is not None:
        return default
    raise PinError(f"{name} is not set")


def http_get_bytes(url: str, headers: dict[str, str], description: str, timeout: int = 60, retries: int = 5) -> bytes:
    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            status = error.code
            if status == 404:
                raise HttpError(status, description) from None
            if status in (429, 500, 502, 503, 504) and attempt < retries - 1:
                retry_after = error.headers.get("Retry-After") if error.headers else None
                delay = float(retry_after) if retry_after and retry_after.isdigit() else min(2**attempt, 15)
                time.sleep(delay)
                continue
            raise HttpError(status, description) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as error:
            last_error = error
            if attempt < retries - 1:
                time.sleep(min(2**attempt, 15))
                continue
    raise PinError(f"{description} failed") from None


def github_get_json(path: str, description: str) -> object:
    headers = {
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "nix-cache-pins",
    }
    raw = http_get_bytes(API_URL + path, headers, description)
    try:
        return json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise PinError(f"{description} returned invalid JSON") from None


def run_git(args: list[str], timeout: int = 300, cwd: str | None = None) -> str:
    command = ["git"]
    if cwd is not None:
        command += ["-C", cwd]
    command += args
    env = os.environ.copy()
    env.update(GIT_ENV)
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        raise PinError("a repository read timed out") from None
    if result.returncode != 0:
        raise PinError(f"a repository read failed (exit {result.returncode})")
    return result.stdout


def make_git_env() -> dict[str, str]:
    global GIT_CONFIG_PATH
    handle, path = tempfile.mkstemp(prefix="nix-cache-pins-gitconfig-")
    os.close(handle)
    os.chmod(path, 0o600)
    auth = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    with open(path, "w", encoding="utf-8") as handle_file:
        handle_file.write(
            '[url "https://github.com/"]\n'
            "\tinsteadOf = ssh://git@github.com/\n"
            '[url "https://github.com/"]\n'
            "\tinsteadOf = git@github.com:\n"
            '[http "https://github.com/"]\n'
            f"\textraheader = AUTHORIZATION: basic {auth}\n"
        )
    GIT_CONFIG_PATH = path
    return {"GIT_CONFIG_GLOBAL": path, "GIT_TERMINAL_PROMPT": "0"}


def cleanup_git_config() -> None:
    if GIT_CONFIG_PATH and os.path.exists(GIT_CONFIG_PATH):
        os.unlink(GIT_CONFIG_PATH)


def list_org_repos() -> list[dict]:
    repos: list[dict] = []
    page = 1
    while True:
        data = github_get_json(
            f"/orgs/{urllib.parse.quote(ORG, safe='')}/repos?per_page=100&page={page}&type=all",
            "listing repositories",
        )
        if not isinstance(data, list):
            raise PinError("listing repositories returned an unexpected shape")
        if not data:
            break
        for entry in data:
            if not isinstance(entry, dict):
                raise PinError("listing repositories returned an unexpected entry")
            name = entry.get("name")
            full_name = entry.get("full_name")
            branch = entry.get("default_branch")
            if not (isinstance(name, str) and REPO_RE.match(name) and isinstance(full_name, str) and isinstance(branch, str) and branch):
                raise PinError("listing repositories returned a repository without a name or default branch")
            if not full_name.startswith(f"{ORG}/"):
                raise PinError("listing repositories returned a repository outside the organization")
            repos.append({"name": name, "full_name": full_name, "default_branch": branch})
        if len(data) < 100:
            break
        page += 1
        if page > 100:
            raise PinError("listing repositories did not finish")
    if not repos:
        raise PinError("no repositories were available")
    return repos


def partial_clone_paths(repo: dict) -> list[str]:
    temporary = tempfile.mkdtemp(prefix="nix-cache-pins-clone-")
    try:
        clone = os.path.join(temporary, "repo")
        run_git(
            [
                "clone",
                "--depth",
                "1",
                "--filter=blob:none",
                "--no-checkout",
                "--quiet",
                "--branch",
                repo["default_branch"],
                f"https://github.com/{repo['full_name']}.git",
                clone,
            ]
        )
        output = run_git(["ls-tree", "-r", "--name-only", "HEAD"], cwd=clone)
        return [line for line in output.splitlines() if line]
    finally:
        shutil.rmtree(temporary, ignore_errors=True)


def repo_paths(repo: dict) -> list[str]:
    owner_repo = urllib.parse.quote(repo["full_name"], safe="/")
    branch = urllib.parse.quote(repo["default_branch"], safe="")
    try:
        tree = github_get_json(
            f"/repos/{owner_repo}/git/trees/{branch}?recursive=1",
            "reading a repository tree",
        )
    except HttpError as error:
        if error.status == 409:
            return []
        raise
    if not isinstance(tree, dict) or not isinstance(tree.get("tree"), list):
        raise PinError("reading a repository tree returned an unexpected shape")
    if tree.get("truncated"):
        return partial_clone_paths(repo)
    paths: list[str] = []
    for entry in tree["tree"]:
        if not isinstance(entry, dict):
            continue
        path = entry.get("path")
        if entry.get("type") == "blob" and isinstance(path, str):
            paths.append(path)
    return paths


def read_repo_file(repo: dict, path: str) -> str:
    owner_repo = urllib.parse.quote(repo["full_name"], safe="/")
    encoded_path = urllib.parse.quote(path, safe="/")
    branch = urllib.parse.quote(repo["default_branch"], safe="")
    data = github_get_json(
        f"/repos/{owner_repo}/contents/{encoded_path}?ref={branch}",
        "reading a repository file",
    )
    if not isinstance(data, dict) or data.get("type") != "file" or not isinstance(data.get("content"), str):
        raise PinError("a repository file could not be read")
    try:
        raw = base64.b64decode(data["content"])
        return raw.decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        raise PinError("a repository file could not be decoded") from None


def default_branch_head(repo: dict) -> str:
    owner_repo = urllib.parse.quote(repo["full_name"], safe="/")
    branch = urllib.parse.quote(repo["default_branch"], safe="/")
    data = github_get_json(
        f"/repos/{owner_repo}/git/ref/heads/{branch}",
        "reading a default branch head",
    )
    if not isinstance(data, dict) or not isinstance(data.get("object"), dict):
        raise PinError("reading a default branch head returned an unexpected shape")
    sha = data["object"].get("sha")
    kind = data["object"].get("type")
    if kind != "commit" or not isinstance(sha, str) or not REV_RE.match(sha):
        raise PinError("reading a default branch head returned an invalid commit")
    return sha


def pin_from_locked(locked: dict) -> tuple[str, str] | None:
    kind = locked.get("type")
    repo_name: str | None = None
    if kind == "github":
        owner = locked.get("owner")
        if isinstance(owner, str) and owner.lower() == ORG.lower():
            candidate = locked.get("repo")
            if isinstance(candidate, str):
                repo_name = candidate
    elif kind == "git":
        url = locked.get("url")
        if isinstance(url, str):
            match = GIT_URL_RE.match(url)
            if match and match.group(1).lower() == ORG.lower():
                repo_name = match.group(2)
    if repo_name is None:
        return None
    rev = locked.get("rev")
    if not REPO_RE.match(repo_name) or not isinstance(rev, str) or not REV_RE.match(rev):
        raise PinError("a lock file contains an invalid pinned revision")
    return repo_name, rev


def pins_from_lockfile(text: str) -> set[tuple[str, str]]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        raise PinError("a lock file is not valid JSON") from None
    if not isinstance(data, dict) or not isinstance(data.get("nodes"), dict):
        raise PinError("a lock file has no nodes")
    pins: set[tuple[str, str]] = set()
    for node in data["nodes"].values():
        if not isinstance(node, dict) or node.get("flake") is False:
            continue
        locked = node.get("locked")
        if not isinstance(locked, dict):
            continue
        pin = pin_from_locked(locked)
        if pin is not None:
            pins.add(pin)
    return pins


def workflow_pins(text: str) -> set[tuple[str, str]]:
    org = re.escape(ORG)
    pinned: set[tuple[str, str]] = set()
    for match in re.finditer(
        rf"github:{org}/([A-Za-z0-9_.-]+)/([0-9a-f]{{40}})(?![0-9a-f])",
        text,
        re.IGNORECASE,
    ):
        if REPO_RE.match(match.group(1)):
            pinned.add((match.group(1), match.group(2).lower()))
    for match in re.finditer(
        rf"github:{org}/([A-Za-z0-9_.-]+)\?ref=([0-9a-f]{{40}})(?![0-9a-f])",
        text,
        re.IGNORECASE,
    ):
        if REPO_RE.match(match.group(1)):
            pinned.add((match.group(1), match.group(2).lower()))
    return pinned


def discover_repo(repo: dict, repos_by_name: dict[str, str]) -> tuple[set[tuple[str, str]], int, int, bool]:
    paths = repo_paths(repo)
    pins: set[tuple[str, str]] = set()
    lock_count = 0
    workflow_count = 0
    for path in paths:
        if path == "flake.lock" or path.endswith("/flake.lock"):
            lock_count += 1
            text = read_repo_file(repo, path)
            for pinned_repo, rev in pins_from_lockfile(text):
                canonical = repos_by_name.get(pinned_repo.lower(), pinned_repo)
                pins.add((canonical, rev))
        elif WORKFLOW_PATH_RE.match(path) and not VENDORED_PATH_RE.search(path):
            workflow_count += 1
            text = read_repo_file(repo, path)
            for pinned_repo, rev in workflow_pins(text):
                canonical = repos_by_name.get(pinned_repo.lower(), pinned_repo)
                pins.add((canonical, rev))
    has_root_flake = "flake.nix" in paths
    if has_root_flake:
        pins.add((repo["name"], default_branch_head(repo)))
    return pins, lock_count, workflow_count, has_root_flake


def discover_pins(repos: list[dict]) -> dict:
    repos_by_name = {repo["name"].lower(): repo["name"] for repo in repos}
    pins: set[tuple[str, str]] = set()
    lock_count = 0
    workflow_count = 0
    root_flake_count = 0
    failures: collections.Counter[str] = collections.Counter()

    def task(repo: dict) -> tuple[set[tuple[str, str]], int, int, bool, str | None]:
        try:
            found, locks, workflows, has_root = discover_repo(repo, repos_by_name)
            return found, locks, workflows, has_root, None
        except PinError as error:
            return set(), 0, 0, False, error_class(error)
        except Exception:
            return set(), 0, 0, False, "unexpected_discovery_error"

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(12, max(1, len(repos)))) as pool:
        futures = [pool.submit(task, repo) for repo in repos]
        for future in concurrent.futures.as_completed(futures):
            found, locks, workflows, has_root, failure = future.result()
            if failure is not None:
                failures[failure] += 1
                continue
            pins.update(found)
            lock_count += locks
            workflow_count += workflows
            if has_root:
                root_flake_count += 1
    return {
        "pins": pins,
        "repositories": len(repos),
        "lock_files": lock_count,
        "workflow_files": workflow_count,
        "root_flakes": root_flake_count,
        "discovery_failures": failures,
    }


def error_class(error: BaseException) -> str:
    if isinstance(error, HttpError):
        return f"http_{error.status}"
    message = str(error).lower()
    if "timed out" in message:
        return "timeout"
    return "discovery_error"


def evaluate_error_class(stderr: str, returncode: int) -> str:
    text = stderr.lower()
    if re.search(r"cannot build .* during evaluation|allow-import-from-derivation|platform mismatch|failed to find a machine for remote build", text):
        return "import_from_derivation"
    if re.search(r"unable to download|failed to download|http error 4\d\d|not found|repository not found|does not exist|could not find|error fetching|could not resolve", text):
        return "flake_fetch"
    if re.search(r"is not a flake|does not provide a .flake.|does not have a 'flake'", text):
        return "not_a_flake"
    if re.search(r"evaluation aborted|evaluation aborted\(", text):
        return "evaluation_aborted"
    if re.search(r"infinite recursion", text):
        return "infinite_recursion"
    if re.search(r"assertion .* failed|assertion failed", text):
        return "assertion_failed"
    if re.search(r"attribute .* missing", text):
        return "missing_attribute"
    if returncode == 124:
        return "timeout"
    return "evaluation_error"


def evaluate_pin(repo_name: str, rev: str, timeout: int) -> tuple[list[str], str | None]:
    reference = f"github:{ORG}/{repo_name}/{rev}"
    systems_nix = "[ " + " ".join(json.dumps(system) for system in SYSTEMS) + " ]"
    expression = NIX_EXPRESSION % (json.dumps(reference), systems_nix)
    command = [
        "nix",
        "--extra-experimental-features",
        "nix-command flakes",
        "eval",
        "--impure",
        "--json",
        "--no-update-lock-file",
        "--expr",
        expression,
    ]
    env = os.environ.copy()
    env.update(GIT_ENV)
    nix_config = env.get("NIX_CONFIG", "")
    env["NIX_CONFIG"] = (nix_config + "\n" if nix_config else "") + f"access-tokens = github.com={TOKEN}\n"
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return [], "timeout"
    if result.returncode != 0:
        return [], evaluate_error_class(result.stderr, result.returncode)
    try:
        evaluated = json.loads(result.stdout)
    except json.JSONDecodeError:
        return [], "invalid_evaluation_output"
    if not isinstance(evaluated, dict):
        return [], "invalid_evaluation_output"
    hashes: set[str] = set()
    for system in SYSTEMS:
        values = evaluated.get(system)
        if values is None:
            continue
        if not isinstance(values, list):
            return [], "invalid_evaluation_output"
        for value in values:
            if not isinstance(value, str):
                return [], "invalid_evaluation_output"
            match = STORE_PATH_RE.match(value)
            if not match:
                return [], "invalid_evaluation_output"
            hashes.add(match.group(1))
    return sorted(hashes), None


def evaluate_pins(
    pins: set[tuple[str, str]],
    known_repos: set[str],
    jobs: int,
    timeout: int,
) -> tuple[list[str], collections.Counter[str]]:
    hashes: set[str] = set()
    failures: collections.Counter[str] = collections.Counter()
    known = [pin for pin in sorted(pins) if pin[0].lower() in known_repos]
    failures["repository_missing"] += len(pins) - len(known)

    def task(pin: tuple[str, str]) -> tuple[list[str], str | None]:
        return evaluate_pin(pin[0], pin[1], timeout)

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        futures = [pool.submit(task, pin) for pin in known]
        for future in concurrent.futures.as_completed(futures):
            found, failure = future.result()
            if failure is not None:
                failures[failure] += 1
            else:
                hashes.update(found)
    return sorted(hashes), failures


def append_summary(lines: list[str]) -> None:
    text = "\n".join(lines)
    print(text, flush=True)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")


def main() -> int:
    global TOKEN, ORG, SYSTEMS, GIT_ENV
    TOKEN = env_value("GH_TOKEN")
    ORG = env_value("NIX_CACHE_ORG", "systemfsoftware")
    SYSTEMS = [item.strip() for item in env_value("NIX_CACHE_SYSTEMS", "x86_64-linux,aarch64-linux").split(",") if item.strip()]
    if not SYSTEMS:
        raise PinError("no Nix systems were configured")
    jobs = max(1, int(env_value("NIX_CACHE_EVAL_JOBS", "6")))
    timeout = max(60, int(env_value("NIX_CACHE_EVAL_TIMEOUT", "900")))
    artifact_dir = env_value("NIX_CACHE_PIN_DIR")
    GIT_ENV = make_git_env()
    try:
        repos = list_org_repos()
        discovered = discover_pins(repos)
        pins: set[tuple[str, str]] = discovered["pins"]
        discovery_failures: collections.Counter[str] = discovered["discovery_failures"]
        if discovery_failures:
            total = sum(discovery_failures.values())
            details = ", ".join(f"{name}: {count}" for name, count in sorted(discovery_failures.items()))
            append_summary(
                [
                    "# Nix cache pins",
                    "",
                    f"- Repositories read: {discovered['repositories']}",
                    f"- Discovery failures: {total} ({details})",
                    "- No artifact uploaded.",
                ]
            )
            return 1
        hashes, evaluation_failures = evaluate_pins(
            pins,
            {repo["name"].lower() for repo in repos},
            jobs,
            timeout,
        )
        if evaluation_failures:
            total = sum(evaluation_failures.values())
            details = ", ".join(f"{name}: {count}" for name, count in sorted(evaluation_failures.items()))
            append_summary(
                [
                    "# Nix cache pins",
                    "",
                    f"- Repositories read: {discovered['repositories']}",
                    f"- Lock files read: {discovered['lock_files']}",
                    f"- Workflow files read: {discovered['workflow_files']}",
                    f"- Pinned revisions: {len(pins)}",
                    f"- Evaluation failures: {total} ({details})",
                    "- No artifact uploaded.",
                ]
            )
            return 1
        generated_at = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        hashes = sorted(set(hashes))
        payload = {"format": FORMAT_VERSION, "generated_at": generated_at, "store_hashes": hashes}
        os.makedirs(artifact_dir, exist_ok=True)
        artifact_path = os.path.join(artifact_dir, ARTIFACT_FILE)
        with open(artifact_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, separators=(",", ":"), sort_keys=True)
            handle.write("\n")
        append_summary(
            [
                "# Nix cache pins",
                "",
                f"- Repositories read: {discovered['repositories']}",
                f"- Lock files read: {discovered['lock_files']}",
                f"- Workflow files read: {discovered['workflow_files']}",
                f"- Root flakes pinned at their head: {discovered['root_flakes']}",
                f"- Pinned revisions evaluated: {len(pins)}",
                f"- Store-path hashes published: {len(hashes)}",
                f"- Artifact format: {FORMAT_VERSION}",
            ]
        )
        return 0
    finally:
        cleanup_git_config()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except PinError as error:
        print(f"::error title=nix-cache-pins::{error}; no artifact uploaded", flush=True)
        sys.exit(1)
    except Exception:
        print("::error title=nix-cache-pins::unexpected script failure; no artifact uploaded", flush=True)
        sys.exit(1)
