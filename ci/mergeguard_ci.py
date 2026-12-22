#!/usr/bin/env python3
"""Run the tests MergeGuard selected for this pull request, or the full suite on any doubt.

Copy this file into your repository and run it from your test workflow (see example-workflow.yml).
Standard library only. Arguments are passed to pytest, before the selected files:

    python ci/mergeguard_ci.py -q

Settings (environment):
    GITHUB_TOKEN        the workflow token; it needs only `checks: read`
    GITHUB_REPOSITORY   set by GitHub Actions
    HEAD_SHA            ${{ github.event.pull_request.head.sha }}
    MERGEGUARD_APP_ID   your MergeGuard App's id: a check run from any other App is ignored
    MERGEGUARD_WAIT     seconds to wait for MergeGuard's result (default 180)

It runs only the selected files when ALL of these hold, and otherwise runs the full suite and says why:
the result comes from your MergeGuard App, is completed, is for this exact commit, says "select",
and every selected path is a .py file that exists inside this checkout and does not look like an
option. Paths are passed to pytest as a list, never through a shell.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

POLL = 10
DEFAULT_WAIT = 180
CHECK_NAME = "MergeGuard"
_BLOCK = re.compile(r"```mergeguard-json\n(.*?)\n```", re.DOTALL)
_SHA = re.compile(r"^[0-9a-f]{40}$")
_REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$")


def parse_block(text: str) -> dict | None:
    m = _BLOCK.search(text or "")
    if m is None:
        return None
    try:
        data = json.loads(m.group(1))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def find_run(runs: list[dict], app_id: int) -> dict | None:
    ours = [r for r in runs if r.get("name") == CHECK_NAME and (r.get("app") or {}).get("id") == app_id
            and r.get("status") == "completed"]
    return max(ours, key=lambda r: r["id"]) if ours else None


def decide(run: dict | None, head_sha: str, root: Path) -> tuple[list[str] | None, str]:
    """(files to run, reason), or (None, reason) for the full suite."""
    if run is None:
        return None, "no MergeGuard result in time"
    block = parse_block((run.get("output") or {}).get("text") or "")
    if block is None:
        return None, "no MergeGuard result in the check run"
    if block.get("version") != 1:
        return None, "unknown MergeGuard result version"
    if block.get("head_sha") != head_sha:
        return None, "the result is for another commit"
    if block.get("mode") == "full":
        return None, f"MergeGuard chose the full suite: {block.get('reason')}"
    if block.get("mode") != "select":
        return None, "unknown mode"
    files = block.get("files")
    if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
        return None, "the selection is not a list of paths"
    if not files:
        return None, "the selection is empty"
    root = root.resolve()
    for f in files:
        if f.startswith("-"):
            return None, f"a selected file looks like an option: {f}"
        if not f.endswith(".py"):
            return None, f"a selected file is not a .py file: {f}"
        real = (root / f).resolve()
        if not real.is_relative_to(root):
            return None, f"a selected file is outside the checkout: {f}"
        if not real.is_file():
            return None, f"a selected file is not in the checkout: {f}"
    return files, str(block.get("reason"))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def github_fetch(url: str, token: str) -> Any:
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname != "api.github.com" or parts.username or parts.port:
        raise ValueError("the token is only ever sent to https://api.github.com")
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}",
                                               "Accept": "application/vnd.github+json",
                                               "X-GitHub-Api-Version": "2022-11-28",
                                               "User-Agent": "mergeguard-ci"})
    with urllib.request.build_opener(_NoRedirect).open(req, timeout=30) as r:
        return json.loads(r.read())


def wait_for_run(fetch: Callable[[str], Any], repo: str, sha: str, app_id: int, wait_s: int,
                 sleep: Callable[[float], None], clock: Callable[[], float]) -> dict | None:
    url = (f"https://api.github.com/repos/{repo}/commits/{sha}/check-runs"
           f"?check_name={CHECK_NAME}&app_id={app_id}&per_page=100")
    start = clock()
    while True:
        run = find_run(fetch(url).get("check_runs") or [], app_id)
        if run is not None:
            return run
        if clock() - start >= wait_s:
            return None
        sleep(POLL)


def _settings(env: dict[str, str]) -> tuple[dict | None, str]:
    names = ("GITHUB_TOKEN", "GITHUB_REPOSITORY", "MERGEGUARD_APP_ID", "HEAD_SHA")
    for name in names:
        if not env.get(name, "").strip():
            return None, f"{name} is not set"
    if not _SHA.match(env["HEAD_SHA"]):
        return None, "HEAD_SHA is not a commit sha"
    if not _REPO.match(env["GITHUB_REPOSITORY"]):
        return None, "GITHUB_REPOSITORY is not owner/name"
    if not env["MERGEGUARD_APP_ID"].isdigit():
        return None, "MERGEGUARD_APP_ID is not a number"
    wait = env.get("MERGEGUARD_WAIT", str(DEFAULT_WAIT))
    if not wait.isdigit() or int(wait) > 3600:
        return None, "MERGEGUARD_WAIT is not a number of seconds up to 3600"
    return {"token": env["GITHUB_TOKEN"], "repo": env["GITHUB_REPOSITORY"], "app_id": int(env["MERGEGUARD_APP_ID"]),
            "sha": env["HEAD_SHA"], "wait": int(wait)}, ""


def main(argv: list[str], env: dict[str, str], fetch: Callable[[str], Any] | None = None,
         run_cmd: Callable[[list[str]], int] = subprocess.call, sleep: Callable[[float], None] = time.sleep,
         clock: Callable[[], float] = time.monotonic, root: Path | None = None) -> int:
    root = root or Path.cwd()
    s, reason = _settings(env)
    files = None
    if s is not None:
        get = fetch or (lambda url: github_fetch(url, s["token"]))
        try:
            run = wait_for_run(get, s["repo"], s["sha"], s["app_id"], s["wait"], sleep, clock)
            files, reason = decide(run, s["sha"], root)
        except Exception as e:  # noqa: BLE001  any doubt runs everything
            files, reason = None, f"could not read MergeGuard's result ({type(e).__name__})"
    cmd = [sys.executable, "-m", "pytest", *argv]
    if files:
        n = len(files)
        print(f"MergeGuard: running {n} selected test file{'s' if n != 1 else ''} ({reason})", flush=True)
        cmd += files
    else:
        print(f"MergeGuard: running the full suite: {reason}", flush=True)
    return run_cmd(cmd)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], dict(os.environ)))
