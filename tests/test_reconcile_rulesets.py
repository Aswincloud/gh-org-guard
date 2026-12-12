"""Unit tests for src/reconcile_rulesets.py.

The module docstring, docs/ARCHITECTURE.md and the README are the spec. All
GitHub access goes through the module's `gh()` helper, which every test
replaces with FakeGitHub (see conftest.py); subprocess/urllib are additionally
booby-trapped so nothing can reach the real API.
"""
import re

import pytest
import yaml

from conftest import (ORG, RECONCILER, ROOT, TEAM_ID, TEMPLATES, FakeGitHub,
                      _res, load_module)

TMPL_CO = ".github/templates/CODEOWNERS.tmpl"
TMPL_CALLER = ".github/templates/auto-approve-caller.yml.tmpl"
CO_FILE = ".github/CODEOWNERS"
CALLER = ".github/workflows/auto-approve.yml"
ALL_FILES = (CO_FILE, CALLER)
WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


# --------------------------------------------------------------------------
# fixtures / helpers
# --------------------------------------------------------------------------

@pytest.fixture
def load(monkeypatch):
    def _load(dry_run=False, **env):
        base = {"ORG": ORG, "DRY_RUN": "true" if dry_run else "false",
                "BYPASS_TEAM": None, "TEMPLATES_DIR": None,
                "GITHUB_STEP_SUMMARY": None}
        base.update(env)
        return load_module(RECONCILER, "reconcile_rulesets", monkeypatch, base)
    return _load


@pytest.fixture
def rr(load):
    return load()


@pytest.fixture
def fake():
    return FakeGitHub(templates={TMPL_CO: "* @test-org/admins\n",
                                 TMPL_CALLER: "name: caller\n"})


def wire(mod, fake, monkeypatch):
    monkeypatch.setattr(mod, "gh", fake)
    return fake


def run_main(mod, capsys):
    code = 0
    try:
        mod.main()
    except SystemExit as e:
        code = e.code
    out = capsys.readouterr().out
    rows = {}
    for line in out.splitlines():
        parts = [p.strip() for p in line.strip().strip("|").split("|")]
        if line.startswith("| ") and len(parts) == 3 and parts[0] != "repo":
            rows[parts[0]] = (parts[1], parts[2])
    return code, rows, out


def in_sync_repo(mod, fake, name, files=ALL_FILES):
    fake.add_repo(name, files=files, rulesets=[
        mod.baseline_payload(), mod.codeowner_payload(TEAM_ID)])


def ruleset_writes(fake):
    return [c for c in fake.writes if "/rulesets" in c.path]


# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

class TestConfig:
    def test_org_is_required(self, load):
        with pytest.raises(SystemExit, match="ORG env var is required"):
            load(ORG=None)

    def test_default_is_dry_run(self, load):
        assert load(DRY_RUN=None).DRY_RUN is True

    @pytest.mark.parametrize("val,expect", [("false", False), (" False", False),
                                            ("true", True), ("0", True),
                                            ("", True)])
    def test_only_literal_false_enforces(self, load, val, expect):
        assert load(DRY_RUN=val).DRY_RUN is expect

    def test_action_defaults_to_dry_run_and_wires_env(self):
        action = yaml.safe_load((ROOT / "action.yml").read_text())
        assert action["inputs"]["dry-run"]["default"] == "true"
        (step,) = action["runs"]["steps"]
        env = step["env"]
        assert env["DRY_RUN"] == "${{ inputs.dry-run }}"
        assert env["ORG"] == "${{ inputs.org }}"
        assert env["BYPASS_TEAM"] == "${{ inputs.bypass-team }}"
        assert env["TEMPLATES_DIR"].endswith("/templates")
        assert "src/reconcile_rulesets.py" in step["run"]


# --------------------------------------------------------------------------
# payload builders
# --------------------------------------------------------------------------

class TestPayloads:
    def test_baseline_rule_types(self, rr):
        assert [r["type"] for r in rr.baseline_rules()] == [
            "deletion", "non_fast_forward", "pull_request", "merge_queue"]

    def test_baseline_has_no_review_gate(self, rr):
        p = next(r for r in rr.baseline_rules()
                 if r["type"] == "pull_request")["parameters"]
        assert p["required_approving_review_count"] == 0
        assert p["require_code_owner_review"] is False
        assert p["required_review_thread_resolution"] is True

    def test_baseline_merge_queue(self, rr):
        p = next(r for r in rr.baseline_rules()
                 if r["type"] == "merge_queue")["parameters"]
        assert (p["merge_method"], p["grouping_strategy"],
                p["min_entries_to_merge"],
                p["min_entries_to_merge_wait_minutes"]) == \
            ("SQUASH", "ALLGREEN", 1, 0)

    def test_codeowner_rules(self, rr):
        (rule,) = rr.codeowner_rules()
        assert rule["type"] == "pull_request"
        assert rule["parameters"]["required_approving_review_count"] == 1
        assert rule["parameters"]["require_code_owner_review"] is True

    def test_baseline_bypass_is_org_admin_breakglass(self, rr):
        p = rr.baseline_payload()
        assert p["name"] == "org-baseline"
        assert p["bypass_actors"] == [{"actor_id": 1,
                                       "actor_type": "OrganizationAdmin",
                                       "bypass_mode": "always"}]

    def test_codeowner_bypass_is_team_exempt_only(self, rr):
        p = rr.codeowner_payload(TEAM_ID)
        assert p["name"] == "org-codeowner-review"
        assert p["bypass_actors"] == [{"actor_id": TEAM_ID,
                                       "actor_type": "Team",
                                       "bypass_mode": "exempt"}]

    @pytest.mark.parametrize("which", ["baseline", "codeowner"])
    def test_targets_default_branch_active(self, rr, which):
        p = rr.baseline_payload() if which == "baseline" \
            else rr.codeowner_payload(TEAM_ID)
        assert p["target"] == "branch" and p["enforcement"] == "active"
        assert p["conditions"]["ref_name"]["include"] == ["~DEFAULT_BRANCH"]


# --------------------------------------------------------------------------
# norm() / drift
# --------------------------------------------------------------------------

class TestNorm:
    def n(self, rr, rules=None, bypass=None):
        p = rr.baseline_payload()
        return rr.norm(p["rules"] if rules is None else rules,
                       rr.MANAGED_BASELINE,
                       p["bypass_actors"] if bypass is None else bypass)

    def test_org_admin_null_id_equals_written_id(self, rr):
        echoed = [{"actor_id": None, "actor_type": "OrganizationAdmin",
                   "bypass_mode": "always"}]
        assert self.n(rr, bypass=echoed) == self.n(rr)

    def test_unmanaged_changes_ignored(self, rr):
        rules = rr.baseline_rules()
        rules[2]["parameters"]["dismiss_stale_reviews_on_push"] = True
        rules.append({"type": "required_linear_history"})
        assert self.n(rr, rules=rules) == self.n(rr)

    @pytest.mark.parametrize("idx,key,val", [
        (2, "required_approving_review_count", 1),
        (2, "require_code_owner_review", True),
        (2, "required_review_thread_resolution", False),
        (3, "merge_method", "REBASE"),
        (3, "min_entries_to_merge", 3),
    ])
    def test_managed_change_is_drift(self, rr, idx, key, val):
        rules = rr.baseline_rules()
        rules[idx]["parameters"][key] = val
        assert self.n(rr, rules=rules) != self.n(rr)

    def test_missing_rule_is_drift(self, rr):
        assert self.n(rr, rules=rr.baseline_rules()[1:]) != self.n(rr)

    def test_bypass_list_compared_exactly(self, rr):
        p = rr.codeowner_payload(TEAM_ID)
        want = rr.norm(p["rules"], rr.MANAGED_CODEOWNER, p["bypass_actors"])
        for bad in ([],
                    [dict(p["bypass_actors"][0], bypass_mode="always")],
                    [dict(p["bypass_actors"][0], actor_id=1)],
                    p["bypass_actors"] + [{"actor_type": "OrganizationAdmin",
                                           "actor_id": 1,
                                           "bypass_mode": "always"}]):
            assert rr.norm(p["rules"], rr.MANAGED_CODEOWNER, bad) != want


class TestDriftInMain:
    def test_in_sync_no_writes(self, rr, fake, monkeypatch, capsys):
        wire(rr, fake, monkeypatch)
        in_sync_repo(rr, fake, "app")
        code, rows, _ = run_main(rr, capsys)
        assert (code, rows["app"], fake.writes) == (0, ("in-sync", ""), [])

    def test_enforce_converges(self, rr, fake, monkeypatch, capsys):
        wire(rr, fake, monkeypatch)
        fake.add_repo("app", files=ALL_FILES, auto_merge=False)
        run_main(rr, capsys)
        assert len(ruleset_writes(fake)) == 2
        fake.calls.clear()
        code, rows, _ = run_main(rr, capsys)
        assert rows["app"] == ("in-sync", "") and fake.writes == []

    def test_drift_is_put_to_existing_id(self, rr, fake, monkeypatch, capsys):
        wire(rr, fake, monkeypatch)
        in_sync_repo(rr, fake, "app")
        base = fake.ruleset_by_name("app", "org-baseline")
        base["rules"] = [r for r in base["rules"] if r["type"] != "merge_queue"]
        run_main(rr, capsys)
        (w,) = fake.writes
        assert (w.method, w.path) == ("PUT",
                                      f"repos/{ORG}/app/rulesets/{base['id']}")
        assert w.body == rr.baseline_payload()

    def test_codeowner_bypass_drift_is_put(self, rr, fake, monkeypatch, capsys):
        wire(rr, fake, monkeypatch)
        in_sync_repo(rr, fake, "app")
        co = fake.ruleset_by_name("app", "org-codeowner-review")
        co["bypass_actors"] = []
        run_main(rr, capsys)
        (w,) = fake.writes
        assert w.method == "PUT" and w.path.endswith(f"/{co['id']}")

    def test_non_active_enforcement_is_drift(self, rr, fake, monkeypatch,
                                             capsys):
        wire(rr, fake, monkeypatch)
        in_sync_repo(rr, fake, "app")
        fake.ruleset_by_name("app", "org-baseline")["enforcement"] = "disabled"
        run_main(rr, capsys)
        assert [c.method for c in fake.writes] == ["PUT"]


# --------------------------------------------------------------------------
# classification
# --------------------------------------------------------------------------

class TestClassification:
    @pytest.mark.parametrize("flags,why", [
        ({"private": True}, "private (needs Pro/Team)"),
        ({"archived": True}, "archived"),
        ({"fork": True}, "fork"),
        ({"is_template": True}, "template"),
        ({"default_branch": None}, "empty"),
        ({}, None),
    ])
    def test_skip_reason(self, rr, flags, why):
        repo = {"private": False, "archived": False, "fork": False,
                "is_template": False, "default_branch": "main"}
        repo.update(flags)
        assert rr.skip_reason(repo) == why

    def test_skipped_repos_never_touched(self, rr, fake, monkeypatch, capsys):
        wire(rr, fake, monkeypatch)
        for n, kw in [("p", {"private": True}), ("a", {"archived": True}),
                      ("f", {"fork": True}), ("t", {"is_template": True})]:
            fake.add_repo(n, **kw)
        code, rows, out = run_main(rr, capsys)
        assert code == 0 and "skip=4" in out
        assert all(rows[n][0] == "skip" for n in "paft")
        assert [c.path for c in fake.calls if "/repos" not in c.path
                and "/teams/" not in c.path and "contents/.github/templates"
                not in c.path] == []

    def test_auto_merge_enabled_and_noted(self, rr, fake, monkeypatch, capsys):
        wire(rr, fake, monkeypatch)
        in_sync_repo(rr, fake, "app")
        fake.auto_merge["app"] = False
        _, rows, _ = run_main(rr, capsys)
        assert rows["app"] == ("REVIEW", "auto-merge on")
        assert [(c.method, c.path) for c in fake.writes] == [
            ("PATCH", f"repos/{ORG}/app")]

    def test_self_repo_caller_considered_present(self, rr, fake, monkeypatch,
                                                 capsys):
        wire(rr, fake, monkeypatch)
        in_sync_repo(rr, fake, ".github")
        _, rows, _ = run_main(rr, capsys)
        assert rows[".github"] == ("in-sync", "")
        assert rr.ensure_files(".github", "main", "x", "y") == (True, True,
                                                                "self")


# --------------------------------------------------------------------------
# deadlock-safe ordering
# --------------------------------------------------------------------------

class TestDeadlockOrdering:
    @pytest.mark.parametrize("missing", [CALLER, CO_FILE])
    def test_drop_write_raise(self, rr, fake, monkeypatch, capsys, missing):
        wire(rr, fake, monkeypatch)
        in_sync_repo(rr, fake, "app",
                     files=tuple(f for f in ALL_FILES if f != missing))
        old = fake.ruleset_by_name("app", "org-codeowner-review")["id"]
        code, rows, _ = run_main(rr, capsys)
        assert [(c.method, c.path) for c in fake.writes] == [
            ("DELETE", f"repos/{ORG}/app/rulesets/{old}"),
            ("PUT", f"repos/{ORG}/app/contents/{missing}"),
            ("POST", f"repos/{ORG}/app/rulesets"),
        ]
        assert fake.writes[-1].body["name"] == "org-codeowner-review"
        assert code == 0 and rows["app"][0] == "REVIEW"

    def test_fresh_repo_review_only_after_both_files(self, rr, fake,
                                                     monkeypatch, capsys):
        wire(rr, fake, monkeypatch)
        fake.add_repo("app")
        run_main(rr, capsys)
        puts = [i for i, c in enumerate(fake.calls)
                if c.method == "PUT" and "/contents/" in c.path]
        co = fake.index(lambda c: c.method == "POST" and
                        c.body["name"] == "org-codeowner-review")
        assert len(puts) == 2 and co > max(puts)

    @pytest.mark.parametrize("stderr,note", [
        ("Resource not accessible by integration",
         "needs App contents/workflows:write"),
        ("workflow scope may be required", "needs App contents/workflows:write"),
        ("Repository rule violations found",
         "branch protected (floor not applied first?)"),
    ])
    def test_unwritable_files_hold_at_floor(self, rr, fake, monkeypatch, capsys,
                                            stderr, note):
        wire(rr, fake, monkeypatch)
        in_sync_repo(rr, fake, "app", files=(CO_FILE,))
        fake.fail("PUT", "/contents/", stderr)
        code, rows, _ = run_main(rr, capsys)
        assert code == 0
        assert rows["app"] == ("FLOOR", f"caller:{note}")
        assert fake.ruleset_by_name("app", "org-codeowner-review") is None
        assert fake.ruleset_by_name("app", "org-baseline") is not None

    def test_missing_templates_hold_at_floor(self, rr, fake, monkeypatch,
                                             capsys):
        fake.templates.clear()
        wire(rr, fake, monkeypatch)
        fake.add_repo("app")
        _, rows, _ = run_main(rr, capsys)
        assert rows["app"] == ("FLOOR", "no auto-approver yet -> floor only")
        assert [c.body["name"] for c in ruleset_writes(fake)] == ["org-baseline"]


# --------------------------------------------------------------------------
# templates (TEMPLATES_DIR / action mode vs. API mode)
# --------------------------------------------------------------------------

class TestTemplates:
    def test_local_templates_substitute_org_and_skip_api(self, load, fake,
                                                         monkeypatch):
        mod = load(TEMPLATES_DIR=str(TEMPLATES))
        wire(mod, fake, monkeypatch)
        co = mod.read_template(mod.TMPL_CODEOWNERS)
        caller = mod.read_template(mod.TMPL_CALLER)
        assert "YOUR_ORG" not in co + caller
        assert f"@{ORG}/admins" in co
        assert fake.calls == []

    def test_local_template_missing_is_none(self, load, tmp_path):
        mod = load(TEMPLATES_DIR=str(tmp_path))
        assert mod.read_template(mod.TMPL_CALLER) is None

    def test_api_template_decoded(self, rr, fake, monkeypatch):
        wire(rr, fake, monkeypatch)
        assert rr.read_template(TMPL_CALLER) == "name: caller\n"
        fake.fail("GET", "contents/", "404")
        assert rr.read_template(TMPL_CALLER) is None


# --------------------------------------------------------------------------
# DRY_RUN
# --------------------------------------------------------------------------

class TestDryRun:
    def test_whole_org_no_writes(self, load, fake, monkeypatch, capsys):
        mod = load(dry_run=True)
        wire(mod, fake, monkeypatch)
        fake.add_repo("fresh", auto_merge=False)
        in_sync_repo(mod, fake, "drift")
        fake.ruleset_by_name("drift", "org-baseline")["enforcement"] = "evaluate"
        in_sync_repo(mod, fake, "lost", files=(CO_FILE,))
        code, rows, out = run_main(mod, capsys)
        assert code == 0
        assert [c for c in fake.calls if c.method in WRITE_METHODS] == []
        assert "DRY-RUN (no changes)" in out
        assert rows["fresh"] == ("FLOOR", "would add CODEOWNERS; would add "
                                 "caller; would enable auto-merge")
        assert rows["lost"] == ("FLOOR", "would add caller")

    def test_choke_points(self, load, fake, monkeypatch):
        mod = load(dry_run=True)
        wire(mod, fake, monkeypatch)
        fake.add_repo("app", auto_merge=False)
        assert mod.put_ruleset("app", None, {}) is None
        assert mod.put_ruleset("app", {"id": 1}, {}) is None
        assert mod.delete_ruleset("app", {"id": 1}) is None
        assert mod.ensure_repo_settings("app") == "would enable auto-merge"
        assert fake.writes == []


# --------------------------------------------------------------------------
# error / BLOCKED reporting
# --------------------------------------------------------------------------

class TestErrors:
    def test_repo_list_failure(self, rr, fake, monkeypatch):
        wire(rr, fake, monkeypatch)
        fake.fail("GET", f"orgs/{ORG}/repos", "boom")
        with pytest.raises(SystemExit) as e:
            rr.main()
        assert e.value.code == 2

    def test_unknown_team_refuses_before_writes(self, load, fake, monkeypatch,
                                                capsys):
        mod = load(BYPASS_TEAM="ghost")
        wire(mod, fake, monkeypatch)
        fake.add_repo("app")
        with pytest.raises(SystemExit) as e:
            mod.main()
        assert e.value.code == 2 and fake.writes == []

    def test_team_id_bad_json(self, rr, monkeypatch):
        monkeypatch.setattr(rr, "gh", lambda *a, **k: _res(0, "[]"))
        assert rr.team_id("admins") is None

    def test_error_row_does_not_stop_run(self, rr, fake, monkeypatch, capsys):
        wire(rr, fake, monkeypatch)
        fake.add_repo("bad")
        in_sync_repo(rr, fake, "good")
        fake.fail("GET", "/bad/rulesets", "gh: HTTP 500")
        code, rows, out = run_main(rr, capsys)
        assert code == 1 and rows["bad"] == ("error", "gh: HTTP 500")
        assert rows["good"] == ("in-sync", "") and "error=1" in out

    def test_missing_admin_permission_is_blocked(self, rr, fake, monkeypatch,
                                                 capsys):
        wire(rr, fake, monkeypatch)
        fake.add_repo("app", files=ALL_FILES)
        fake.fail("POST", "/rulesets", "Resource not accessible by integration")
        code, rows, out = run_main(rr, capsys)
        assert code == 1 and "blocked=1" in out
        assert rows["app"] == ("BLOCKED", "needs App administration:write")
        assert len(ruleset_writes(fake)) == 1   # codeowner never attempted

    def test_step_summary(self, load, fake, monkeypatch, capsys, tmp_path):
        summ = tmp_path / "s.md"
        mod = load(GITHUB_STEP_SUMMARY=str(summ))
        wire(mod, fake, monkeypatch)
        in_sync_repo(mod, fake, "app")
        run_main(mod, capsys)
        assert "in-sync=1" in summ.read_text()


# --------------------------------------------------------------------------
# Findings: strict xfail. Green today, flips to XPASS (red) once fixed.
# Governance behaviour is deliberately NOT changed by this PR.
# --------------------------------------------------------------------------

class TestFindings:
    @pytest.mark.xfail(strict=True, reason=(
        "FINDING: Step 1 ignores delete_ruleset()'s return value and sets "
        "cors=None. If that DELETE fails and the file write then fails, "
        "org-codeowner-review stays on a repo with no auto-approve caller "
        "(the deadlock-prone state the docs forbid) while the report says "
        "FLOOR and the run exits 0."))
    def test_step1_delete_failure_is_reported(self, rr, fake, monkeypatch,
                                              capsys):
        wire(rr, fake, monkeypatch)
        in_sync_repo(rr, fake, "app", files=(CO_FILE,))
        fake.fail("DELETE", "/rulesets/", "Resource not accessible by integration")
        code, rows, _ = run_main(rr, capsys)
        assert fake.ruleset_by_name("app", "org-codeowner-review") is not None
        assert rows["app"][0] in ("BLOCKED", "error") and code == 1

    @pytest.mark.xfail(strict=True, reason=(
        "FINDING: find_ruleset() never checks the per-ruleset GET; a "
        "transient failure raises JSONDecodeError and aborts the whole org "
        "run instead of producing an error row."))
    def test_ruleset_detail_failure_is_error_row(self, rr, fake, monkeypatch,
                                                 capsys):
        wire(rr, fake, monkeypatch)
        in_sync_repo(rr, fake, "app")
        in_sync_repo(rr, fake, "other")
        rid = fake.ruleset_by_name("app", "org-baseline")["id"]
        fake.fail("GET", f"/app/rulesets/{rid}", "HTTP 502")
        _, rows, _ = run_main(rr, capsys)
        assert rows["app"][0] == "error"
        assert rows["other"] == ("in-sync", "")

    @pytest.mark.xfail(strict=True, reason=(
        "FINDING: the scaffolded caller calls "
        "YOUR_ORG/gh-org-guard/.github/workflows/auto-approve.yml@main, but "
        "this repo ships the reusable workflow at workflows/auto-approve.yml "
        "(README: copy it into the org's .github repo). The reconciler only "
        "checks that the caller FILE exists, so it raises repos to REVIEW "
        "behind an auto-approver that cannot resolve."))
    def test_caller_template_points_at_existing_reusable_workflow(self):
        text = (TEMPLATES / "auto-approve-caller.yml.tmpl").read_text()
        m = re.search(r"uses:\s*YOUR_ORG/([^/]+)/(\S+)@", text)
        assert m, "caller template has no reusable-workflow uses:"
        repo, path = m.groups()
        assert repo == "gh-org-guard"
        assert (ROOT / path).is_file()
