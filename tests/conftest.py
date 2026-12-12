"""Shared fixtures for the gh-org-guard tests.

Nothing here talks to GitHub. The reconciler shells out to `gh api`; the
autouse `no_network` fixture makes subprocess/urllib raise, so a test that
forgets to mock the `gh()` helper fails loudly instead of hitting the real API.
"""
import base64
import copy
import importlib.util
import json
import pathlib
import subprocess
import sys
import types
import urllib.request

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
RECONCILER = ROOT / "src" / "reconcile_rulesets.py"
TEMPLATES = ROOT / "templates"

ORG = "test-org"
TEAM_ID = 4242


class NetworkUsed(AssertionError):
    pass


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def boom(*a, **k):
        raise NetworkUsed(f"real network / subprocess call attempted: {a[:1]!r}")

    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", boom)


def load_module(path, name, monkeypatch, env):
    """Import `path` fresh, after applying `env`. The scripts read their
    configuration from the environment at import time, so each test gets its
    own module object."""
    for k, v in env.items():
        if v is None:
            monkeypatch.delenv(k, raising=False)
        else:
            monkeypatch.setenv(k, v)
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, mod)
    spec.loader.exec_module(mod)
    return mod


# --------------------------------------------------------------------------
# Fake `gh api` for reconcile_rulesets.py
# --------------------------------------------------------------------------

def _res(code=0, stdout="", stderr=""):
    return types.SimpleNamespace(returncode=code, stdout=stdout, stderr=stderr)


class Call(types.SimpleNamespace):
    pass


class FakeGitHub:
    """In-memory stand-in for the `gh api` endpoints the reconciler uses.

    Models just enough GitHub behaviour to exercise the decision logic:
      * rulesets are stored and echoed back, with OrganizationAdmin's actor_id
        read back as null (real GitHub does this);
      * a direct file write is refused with "Repository rule violations" while
        an active org-codeowner-review ruleset exists on the repo (its
        pull_request rule blocks direct pushes), so ordering bugs surface;
      * `fail(method, substring, stderr)` injects an error for matching calls.
    """

    def __init__(self, org=ORG, self_repo=".github", templates=None,
                 block_writes_under_codeowner=True):
        self.org = org
        self.self_repo = self_repo
        self.repos = {}
        self.files = {}
        self.rulesets = {}
        self.auto_merge = {}
        self.teams = {"admins": TEAM_ID}
        self.templates = templates if templates is not None else {}
        self.block_writes_under_codeowner = block_writes_under_codeowner
        self.calls = []
        self.failures = []
        self._next_id = 1000

    # ---- setup helpers -------------------------------------------------
    def add_repo(self, name, *, private=False, archived=False, fork=False,
                 is_template=False, default_branch="main", files=(),
                 rulesets=(), auto_merge=True):
        self.repos[name] = {"name": name, "private": private,
                            "archived": archived, "fork": fork,
                            "is_template": is_template,
                            "default_branch": default_branch}
        self.files[name] = set(files)
        self.rulesets[name] = {}
        self.auto_merge[name] = auto_merge
        for rs in rulesets:
            self.store_ruleset(name, rs)

    def store_ruleset(self, repo, body, rs_id=None):
        rs = copy.deepcopy(body)
        rs_id = rs_id or self._new_id()
        rs["id"] = rs_id
        for b in rs.get("bypass_actors", []):
            if b.get("actor_type") == "OrganizationAdmin":
                b["actor_id"] = None  # GitHub echoes null on read
        self.rulesets[repo][rs_id] = rs
        return rs_id

    def ruleset_by_name(self, repo, name):
        for rs in self.rulesets[repo].values():
            if rs["name"] == name:
                return rs
        return None

    def fail(self, method, substring, stderr):
        self.failures.append((method, substring, stderr))

    def _new_id(self):
        self._next_id += 1
        return self._next_id

    # ---- inspection ----------------------------------------------------
    @property
    def writes(self):
        return [c for c in self.calls if c.method != "GET"]

    def index(self, pred):
        for i, c in enumerate(self.calls):
            if pred(c):
                return i
        return None

    # ---- the gh() replacement -------------------------------------------
    def __call__(self, path, *extra, method=None, body=None):
        m = method or "GET"
        self.calls.append(Call(method=m, path=path, extra=extra,
                               body=copy.deepcopy(body)))
        for fm, sub, err in self.failures:
            if fm == m and sub in path:
                return _res(1, "", err)

        if path == f"orgs/{self.org}/repos":
            return _res(0, "\n".join(json.dumps(r) for r in
                                     self.repos.values()))
        tp = f"orgs/{self.org}/teams/"
        if path.startswith(tp):
            slug = path[len(tp):]
            if slug in self.teams:
                return _res(0, json.dumps({"id": self.teams[slug],
                                           "slug": slug}))
            return _res(1, "", "gh: Not Found (HTTP 404)")

        rp = f"repos/{self.org}/"
        assert path.startswith(rp), f"unexpected API path {path}"
        repo, _, sub = path[len(rp):].partition("/")

        if sub == "":
            if m == "GET":
                return _res(0, json.dumps(
                    {"name": repo, "allow_auto_merge": self.auto_merge[repo]}))
            if m == "PATCH":
                assert "allow_auto_merge=true" in extra
                self.auto_merge[repo] = True
                return _res(0, "{}")

        if sub == "rulesets":
            if m == "GET":
                return _res(0, json.dumps(
                    [{"id": i, "name": rs["name"]}
                     for i, rs in self.rulesets[repo].items()]))
            if m == "POST":
                if self.ruleset_by_name(repo, body["name"]):
                    return _res(1, "", "gh: Validation Failed: Name must be "
                                       "unique (HTTP 422)")
                self.store_ruleset(repo, body)
                return _res(0, "{}")

        if sub.startswith("rulesets/"):
            rs_id = int(sub.split("/")[1])
            if rs_id not in self.rulesets[repo]:
                return _res(1, "", "gh: Not Found (HTTP 404)")
            if m == "GET":
                return _res(0, json.dumps(self.rulesets[repo][rs_id]))
            if m == "PUT":
                self.store_ruleset(repo, body, rs_id=rs_id)
                return _res(0, "{}")
            if m == "DELETE":
                del self.rulesets[repo][rs_id]
                return _res(0, "")

        if sub.startswith("contents/"):
            fpath, _, ref = sub[len("contents/"):].partition("?ref=")
            if m == "GET":
                if repo == self.self_repo and fpath in self.templates:
                    enc = base64.b64encode(
                        self.templates[fpath].encode()).decode()
                    return _res(0, json.dumps({"content": enc}))
                if fpath in self.files.get(repo, ()):
                    return _res(0, "{}")
                return _res(1, "", "gh: Not Found (HTTP 404)")
            if m == "PUT":
                cor = self.ruleset_by_name(repo, "org-codeowner-review")
                if self.block_writes_under_codeowner and cor and \
                        cor.get("enforcement") == "active":
                    return _res(1, "", "gh: Repository rule violations "
                                       "found (HTTP 409)")
                self.files[repo].add(fpath)
                return _res(0, "{}")

        raise AssertionError(f"FakeGitHub: unhandled {m} {path}")
