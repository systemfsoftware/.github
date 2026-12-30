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
import glob
import hashlib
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
NIX_CACHE_URL = "https://nix.systemfsoftware.com"
NIX_CACHE_PUBLIC_KEY = "nix-cache-1:wXA8I4DayNW9q6enUyQA/P/nT38pGSTLt374t3gsn7M="
NIX_CACHE_NIXOS_PUBLIC_KEY = "cache.nixos.org-1:6NCHdD59X431o0gWypbMrAURkbJ16ZPMQFGspcDShjY="
STORE_HASH_RE = re.compile(r"^[0-9a-z]{32}$")
STORE_PATH_RE = re.compile(r"^/nix/store/([0-9a-z]{32})-[^/]+$")
REV_RE = re.compile(r"^[0-9a-f]{40}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
GIT_URL_RE = re.compile(
    r"^(?:ssh://git@|https?://(?:[^/@]+@)?|git@)github\.com[:/]([^/]+)/(.+?)(?:\.git)?/?$"
)
WORKFLOW_PATH_RE = re.compile(r"^\.github/workflows/[^/]+\.ya?ml$")
VENDORED_PATH_RE = re.compile(r"(?:^|/)(?:repos|vendor|vendored|third_party|third-party|external|subtrees|subtree)(?:/|$)")

TOKEN = ""
ORG = ""
SYSTEM = ""
GIT_ENV: dict[str, str] = {}
GIT_CONFIG_PATH = ""
NIX_CONFIG_PATH = ""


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


def make_nix_config() -> None:
    global NIX_CONFIG_PATH
    handle, path = tempfile.mkstemp(prefix="nix-cache-pins-nix-")
    os.close(handle)
    os.chmod(path, 0o600)
    with open(path, "w", encoding="utf-8") as handle_file:
        handle_file.write(
            f"access-tokens = github.com={TOKEN}\n"
            f"substituters = https://cache.nixos.org {NIX_CACHE_URL}\n"
            f"trusted-public-keys = {NIX_CACHE_NIXOS_PUBLIC_KEY} {NIX_CACHE_PUBLIC_KEY}\n"
        )
    NIX_CONFIG_PATH = path


def cleanup_nix_config() -> None:
    if NIX_CONFIG_PATH and os.path.exists(NIX_CONFIG_PATH):
        os.unlink(NIX_CONFIG_PATH)


def eval_environment() -> dict[str, str]:
    blocked = {
        "NIX_CONFIG",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GIT_CONFIG_SYSTEM",
        "GIT_ASKPASS",
        "SSH_AUTH_SOCK",
    }
    env = {name: value for name, value in os.environ.items() if name not in blocked}
    env["NIX_USER_CONF_FILES"] = NIX_CONFIG_PATH
    env["GIT_CONFIG_GLOBAL"] = GIT_CONFIG_PATH
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def list_installation_repos() -> list[dict]:
    repos: list[dict] = []
    selection: str | None = None
    page = 1
    while True:
        data = github_get_json(
            f"/installation/repositories?per_page=100&page={page}",
            "listing installation repositories",
        )
        if not isinstance(data, dict):
            raise PinError("listing installation repositories returned an unexpected shape")
        current_selection = data.get("repository_selection")
        if current_selection not in ("all", "selected"):
            raise PinError("listing installation repositories returned an invalid repository selection")
        if selection is None:
            selection = current_selection
        elif current_selection != selection:
            raise PinError("listing installation repositories changed repository selection")
        entries = data.get("repositories")
        if not isinstance(entries, list):
            raise PinError("listing installation repositories returned an unexpected shape")
        for entry in entries:
            if not isinstance(entry, dict):
                raise PinError("listing installation repositories returned an unexpected entry")
            name = entry.get("name")
            full_name = entry.get("full_name")
            branch = entry.get("default_branch")
            if not (isinstance(name, str) and REPO_RE.match(name) and isinstance(full_name, str) and isinstance(branch, str) and branch):
                raise PinError("listing installation repositories returned a repository without a name or default branch")
            if not full_name.startswith(f"{ORG}/"):
                raise PinError("listing installation repositories returned a repository outside the organization")
            inactive = entry.get("archived") is True or entry.get("disabled") is True
            repos.append({"name": name, "full_name": full_name, "default_branch": branch, "inactive": inactive})
        if len(entries) < 100:
            break
        page += 1
        if page > 100:
            raise PinError("listing installation repositories did not finish")
    if selection != "all":
        raise PinError("the installation does not cover every repository; a missing repository cannot be treated as deleted")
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
    active_repos = [repo for repo in repos if not repo.get("inactive")]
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

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(12, max(1, len(active_repos)))) as pool:
        futures = [pool.submit(task, repo) for repo in active_repos]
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
        "inactive_repositories": len(repos) - len(active_repos),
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


def flake_fetch_reason(stderr: str, returncode: int) -> str:
    text = stderr.lower()
    if returncode == 124 or re.search(r"timed out|timeout", text):
        return "timeout"
    status = re.search(r"(?:http error|http|status)\s*(\d{3})", text)
    if status:
        return f"http_{status.group(1)}"
    if re.search(r"could not resolve host|name or service not known|temporary failure in name resolution|getaddrinfo|\bdns\b", text):
        return "dns"
    if re.search(r"\bssl\b|\btls\b|certificate|handshake", text):
        return "tls"
    if re.search(r"connection reset|reset by peer|broken pipe", text):
        return "connection_reset"
    if re.search(r"not found|does not exist|repository not found", text):
        return "not_found"
    if re.search(r"permission denied|access denied|authentication failed|publickey", text):
        return "permission_denied"
    return "other"


def evaluate_error_class(stderr: str, returncode: int) -> str:
    text = stderr.lower()
    if re.search(r"cannot update unlocked flake input", text):
        return "unlocked_flake_input"
    if re.search(r"cannot build .* during evaluation|allow-import-from-derivation|platform mismatch|failed to find a machine for remote build", text):
        return "import_from_derivation"
    if re.search(r"unable to download|failed to download|http error 4\d\d|not found|repository not found|does not exist|could not find|error fetching|could not resolve", text):
        return "flake_fetch"
    if re.search(r"permission denied \(publickey\)|host key verification failed|could not read from remote repository", text):
        return "flake_fetch"
    if re.search(r"is not a flake|does not provide a .flake.|does not have a 'flake'", text):
        return "not_a_flake"
    if re.search(r"while calling the 'throw' builtin", text):
        return "throw"
    if re.search(r"evaluation aborted|evaluation aborted\(", text):
        return "evaluation_aborted"
    if re.search(r"infinite recursion", text):
        return "infinite_recursion"
    if re.search(r"assertion '.*' failed|failed assertion", text):
        return "assertion_failed"
    if re.search(r"attribute .* missing", text):
        return "missing_attribute"
    if returncode == 124:
        return "timeout"
    return "evaluation_error"


def nix_reference(repo_name: str, rev: str) -> str:
    return f"github:{ORG}/{repo_name}/{rev}"


def short_pin_hash(repo_name: str, rev: str) -> str:
    return hashlib.sha256(f"{repo_name}\n{rev}".encode("utf-8")).hexdigest()[:12]


def nix_eval_json(expression: str, timeout: int) -> tuple[object | None, str | None, str | None]:
    command = [
        "nix",
        "--extra-experimental-features",
        "nix-command flakes",
        "eval",
        "--pure-eval",
        "--json",
        "--no-update-lock-file",
        "--show-trace",
        "--expr",
        expression,
    ]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=eval_environment(),
        )
    except subprocess.TimeoutExpired:
        return None, "timeout", None
    if result.returncode != 0:
        failure = evaluate_error_class(result.stderr, result.returncode)
        reason = flake_fetch_reason(result.stderr, result.returncode) if failure == "flake_fetch" else None
        return None, failure, reason
    try:
        return json.loads(result.stdout), None, None
    except json.JSONDecodeError:
        return None, "invalid_evaluation_output", None


def package_set_nix(reference: str, system: str) -> str:
    return f"""
  flake = (builtins.getFlake {reference}).outputs;
  system = {system};
  allPackages = flake.packages or {{}};
  packagesForSystem = if builtins.hasAttr system allPackages then builtins.getAttr system allPackages else {{}};
  allShells = flake.devShells or {{}};
  shells = if builtins.hasAttr system allShells then builtins.getAttr system allShells else {{}};
"""


def batch_expression(repo_name: str, rev: str) -> str:
    body = package_set_nix(json.dumps(nix_reference(repo_name, rev)), json.dumps(SYSTEM))
    return f"""
let
{body}
  names = builtins.attrNames packagesForSystem;
  packagePaths = builtins.concatLists (map (name:
    let value = packagesForSystem.${{name}};
    in if builtins.isAttrs value && value ? outPath then [ value.outPath ] else []
  ) names);
  tryShell = e: let result = builtins.tryEval e; in if result.success then [ result.value ] else [];
  shellPaths = if builtins.hasAttr "default" shells then tryShell ((builtins.getAttr "default" shells).inputDerivation.outPath) else [];
in packagePaths ++ shellPaths
"""


def package_names_expression(repo_name: str, rev: str) -> str:
    body = package_set_nix(json.dumps(nix_reference(repo_name, rev)), json.dumps(SYSTEM))
    return f"""
let
{body}
in builtins.attrNames packagesForSystem
"""


def has_devshell_expression(repo_name: str, rev: str) -> str:
    body = package_set_nix(json.dumps(nix_reference(repo_name, rev)), json.dumps(SYSTEM))
    return f"""
let
{body}
in builtins.hasAttr "default" shells
"""


def package_expression(repo_name: str, rev: str, package_name: str) -> str:
    body = package_set_nix(json.dumps(nix_reference(repo_name, rev)), json.dumps(SYSTEM))
    return f"""
let
{body}
  value = builtins.getAttr {json.dumps(package_name)} packagesForSystem;
in if builtins.isAttrs value && value ? outPath then value.outPath else null
"""


def devshell_expression(repo_name: str, rev: str) -> str:
    body = package_set_nix(json.dumps(nix_reference(repo_name, rev)), json.dumps(SYSTEM))
    return f"""
let
{body}
in (builtins.getAttr "default" shells).inputDerivation.outPath
"""


def store_hashes_from_values(values: object) -> list[str] | None:
    if not isinstance(values, list):
        return None
    hashes: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            return None
        match = STORE_PATH_RE.match(value)
        if not match:
            return None
        hashes.add(match.group(1))
    return sorted(hashes)


def evaluate_pin(repo_name: str, rev: str, batch_timeout: int, package_timeout: int, jobs: int) -> tuple[list[str], str | None, list[tuple[str, str]], str | None]:
    evaluated, failure, reason = nix_eval_json(batch_expression(repo_name, rev), batch_timeout)
    if failure is None:
        hashes = store_hashes_from_values(evaluated)
        if hashes is not None:
            return hashes, None, [], None
        failure = "invalid_evaluation_output"

    names, names_failure, names_reason = nix_eval_json(package_names_expression(repo_name, rev), package_timeout)
    if names_failure is not None:
        return [], names_failure, [], names_reason
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        return [], "invalid_evaluation_output", [], None

    present, present_failure, present_reason = nix_eval_json(has_devshell_expression(repo_name, rev), package_timeout)
    if present_failure is not None:
        return [], present_failure, [], present_reason
    if not isinstance(present, bool):
        return [], "invalid_evaluation_output", [], None

    items = [("package", package_name) for package_name in sorted(names)]
    if present:
        items.append(("devshell", "default"))

    def evaluate_item(item: tuple[str, str]) -> tuple[str | None, str | None, tuple[str, str] | None, str | None]:
        kind, member = item
        expression = package_expression(repo_name, rev, member) if kind == "package" else devshell_expression(repo_name, rev)
        value, item_failure, item_reason = nix_eval_json(expression, package_timeout)
        if item_failure is not None:
            if item_failure in ("assertion_failed", "throw"):
                return None, None, (kind, item_failure), None
            return item_failure, None, None, item_reason
        if value is None:
            return None, None, None, None
        if not isinstance(value, str):
            return "invalid_evaluation_output", None, None, None
        match = STORE_PATH_RE.match(value)
        if not match:
            return "invalid_evaluation_output", None, None, None
        return None, match.group(1), None, None

    hashes = set()
    skipped: list[tuple[str, str]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        results = list(pool.map(evaluate_item, items))
    for item_failure, store_hash, skipped_item, item_reason in results:
        if item_failure is not None:
            return [], item_failure, [], item_reason
        if skipped_item is not None:
            skipped.append(skipped_item)
        if store_hash is not None:
            hashes.add(store_hash)
    if not items:
        return [], failure or "invalid_evaluation_output", [], reason
    return sorted(hashes), None, skipped, None


RETRY_DELAYS = (10, 30)


def evaluate_pin_with_retries(
    pin: tuple[str, str],
    evaluate: object,
    sleep: object = time.sleep,
) -> tuple[list[str], str | None, list[tuple[str, str]], str | None, bool]:
    retried = False
    attempt = 0
    while True:
        found, failure, skipped, reason = evaluate(pin)
        if failure != "flake_fetch" or attempt >= len(RETRY_DELAYS):
            return found, failure, skipped, reason, retried
        sleep(RETRY_DELAYS[attempt])
        retried = True
        attempt += 1


def evaluate_pins(
    pins: set[tuple[str, str]],
    known_repos: set[str],
    jobs: int,
    batch_timeout: int,
    package_timeout: int,
) -> tuple[list[str], collections.Counter[str], list[tuple[str, str, str | None]], list[str], collections.Counter[str], list[tuple[str, str, str]], int]:
    hashes: set[str] = set()
    failures: collections.Counter[str] = collections.Counter()
    failed_pins: list[tuple[str, str, str | None]] = []
    missing_pins: list[str] = []
    skipped: collections.Counter[str] = collections.Counter()
    skipped_pins: list[tuple[str, str, str]] = []
    retried_pins = 0
    known: list[tuple[str, str]] = []
    for pin in sorted(pins):
        if pin[0].lower() in known_repos:
            known.append(pin)
        else:
            missing_pins.append(short_pin_hash(pin[0], pin[1]))

    def task(pin: tuple[str, str]) -> tuple[tuple[str, str], list[str], str | None, list[tuple[str, str]], str | None, bool]:
        found, failure, skipped_items, reason, retried = evaluate_pin_with_retries(
            pin,
            lambda item: evaluate_pin(item[0], item[1], batch_timeout, package_timeout, jobs),
        )
        return pin, found, failure, skipped_items, reason, retried

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        futures = [pool.submit(task, pin) for pin in known]
        for future in concurrent.futures.as_completed(futures):
            pin, found, failure, skipped_items, reason, retried = future.result()
            if retried:
                retried_pins += 1
            if failure is not None:
                failures[failure] += 1
                failed_pins.append((short_pin_hash(pin[0], pin[1]), failure, reason))
            else:
                hashes.update(found)
                digest = short_pin_hash(pin[0], pin[1])
                for kind, item_failure in skipped_items:
                    skipped[f"{kind}_{item_failure}"] += 1
                    skipped_pins.append((digest, kind, item_failure))
    return sorted(hashes), failures, sorted(failed_pins), sorted(missing_pins), skipped, sorted(skipped_pins), retried_pins


def append_summary(lines: list[str]) -> None:
    text = "\n".join(lines)
    print(text, flush=True)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")


def write_json_file(path: str, payload: dict) -> None:
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, separators=(",", ":"), sort_keys=True)
        handle.write("\n")


def main() -> int:
    global TOKEN, ORG, SYSTEM, GIT_ENV
    TOKEN = env_value("GH_TOKEN")
    ORG = env_value("NIX_CACHE_ORG", "systemfsoftware")
    SYSTEM = env_value("NIX_CACHE_SYSTEM")
    jobs = max(1, int(env_value("NIX_CACHE_EVAL_JOBS", "6")))
    batch_timeout = max(60, int(env_value("NIX_CACHE_BATCH_TIMEOUT", "900")))
    package_timeout = max(60, int(env_value("NIX_CACHE_PACKAGE_TIMEOUT", "600")))
    artifact_dir = env_value("NIX_CACHE_PIN_DIR")
    result_path = env_value("NIX_CACHE_RESULT_FILE", os.path.join(artifact_dir, f"pins-{SYSTEM}.json"))
    run_id = env_value("NIX_CACHE_RUN_ID", os.environ.get("GITHUB_RUN_ID", "local"))
    run_attempt = env_value("NIX_CACHE_RUN_ATTEMPT", os.environ.get("GITHUB_RUN_ATTEMPT", "1"))
    GIT_ENV = make_git_env()
    make_nix_config()
    try:
        repos = list_installation_repos()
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
                    f"- System: {SYSTEM}",
                    f"- Repositories read: {discovered['repositories']}",
                    f"- Inactive repositories skipped: {discovered['inactive_repositories']}",
                    f"- Discovery failures: {total} ({details})",
                    "- No artifact uploaded.",
                ]
            )
            return 1
        hashes, evaluation_failures, failed_pins, missing_pins, skipped, skipped_pins, retried_pins = evaluate_pins(
            pins,
            {repo["name"].lower() for repo in repos},
            jobs,
            batch_timeout,
            package_timeout,
        )
        lines = [
            "# Nix cache pins",
            "",
            f"- System: {SYSTEM}",
            f"- Repositories read: {discovered['repositories']}",
            f"- Inactive repositories skipped: {discovered['inactive_repositories']}",
            f"- Lock files read: {discovered['lock_files']}",
            f"- Workflow files read: {discovered['workflow_files']}",
            f"- Root flakes pinned at their head: {discovered['root_flakes']}",
            f"- Pinned revisions: {len(pins)}",
            f"- Pins skipped (repository absent): {len(missing_pins)}",
            f"- Pins retried after flake_fetch: {retried_pins}",
        ]
        for digest in missing_pins:
            lines.append(f"- skipped pin {digest}: repository_absent")
        if skipped:
            total_skipped = sum(skipped.values())
            details = ", ".join(f"{name}: {count}" for name, count in sorted(skipped.items()))
            lines.append(f"- Skipped package/devshell evaluations: {total_skipped} ({details})")
            for digest, kind, item_failure in skipped_pins:
                lines.append(f"- skipped {kind} {digest}: {item_failure}")
        if evaluation_failures:
            total = sum(evaluation_failures.values())
            details = ", ".join(f"{name}: {count}" for name, count in sorted(evaluation_failures.items()))
            lines.append(f"- Evaluation failures: {total} ({details})")
            for digest, failure, reason in failed_pins:
                detail = f":{reason}" if reason else ""
                lines.append(f"- failed pin {digest}: {failure}{detail}")
            lines.append("- No artifact uploaded.")
            append_summary(lines)
            return 1
        generated_at = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        hashes = sorted(set(hashes))
        payload = {
            "format": FORMAT_VERSION,
            "system": SYSTEM,
            "generated_at": generated_at,
            "run_id": run_id,
            "run_attempt": run_attempt,
            "store_hashes": hashes,
        }
        write_json_file(result_path, payload)
        lines.append(f"- Store-path hashes evaluated: {len(hashes)}")
        lines.append(f"- Artifact format: {FORMAT_VERSION}")
        append_summary(lines)
        return 0
    finally:
        cleanup_git_config()
        cleanup_nix_config()


def main_merge() -> int:
    result_dir = env_value("NIX_CACHE_RESULT_DIR")
    artifact_dir = env_value("NIX_CACHE_PIN_DIR")
    expected = sorted(
        set(item.strip() for item in env_value("NIX_CACHE_EXPECTED_SYSTEMS", "x86_64-linux,aarch64-linux").split(",") if item.strip())
    )
    if not expected:
        raise PinError("no expected systems were configured")
    run_id = env_value("NIX_CACHE_RUN_ID", os.environ.get("GITHUB_RUN_ID", "local"))
    run_attempt = env_value("NIX_CACHE_RUN_ATTEMPT", os.environ.get("GITHUB_RUN_ATTEMPT", "1"))
    paths = sorted(glob.glob(os.path.join(result_dir, "*.json")))
    by_system: dict[str, set[str]] = {}
    for path in paths:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            raise PinError("a pin result could not be read") from None
        if not isinstance(data, dict):
            raise PinError("a pin result is malformed")
        if data.get("format") != FORMAT_VERSION:
            raise PinError("a pin result has an unexpected format")
        system = data.get("system")
        if not isinstance(system, str) or system not in expected:
            raise PinError("a pin result names an unexpected system")
        if system in by_system:
            raise PinError("duplicate pin result for a system")
        if data.get("run_id") != run_id or data.get("run_attempt") != run_attempt:
            raise PinError("a pin result did not come from this workflow run")
        values = data.get("store_hashes")
        if not isinstance(values, list) or not all(isinstance(value, str) and STORE_HASH_RE.match(value) for value in values):
            raise PinError("a pin result is malformed")
        by_system[system] = set(values)
    if set(by_system) != set(expected):
        raise PinError("missing a system pin result")
    hashes = sorted(set().union(*by_system.values()))
    if not hashes:
        raise PinError("no store-path hashes were evaluated")
    generated_at = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    payload = {"format": FORMAT_VERSION, "generated_at": generated_at, "store_hashes": hashes}
    write_json_file(os.path.join(artifact_dir, ARTIFACT_FILE), payload)
    append_summary(
        [
            "# Nix cache pins",
            "",
            f"- Systems joined: {len(expected)}",
            f"- Store-path hashes published: {len(hashes)}",
            f"- Artifact format: {FORMAT_VERSION}",
        ]
    )
    return 0


def run() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "merge":
        return main_merge()
    return main()


if __name__ == "__main__":
    try:
        sys.exit(run())
    except PinError as error:
        print(f"::error title=nix-cache-pins::{error}; no artifact uploaded", flush=True)
        sys.exit(1)
    except Exception:
        print("::error title=nix-cache-pins::unexpected script failure; no artifact uploaded", flush=True)
        sys.exit(1)
