# This Source Code Form is subject to the terms of the Mozilla Public License,
# v. 2.0. If a copy of the MPL was not distributed with this file, You can
# obtain one at http://mozilla.org/MPL/2.0/.

import datetime
import hashlib
from unittest.mock import MagicMock

import aiohttp
import pytest
from taskcluster.exceptions import TaskclusterRestFailure
from tcadmin.resources import Hook, Resources

from ciadmin.generate import in_tree_actions, tcyml
from ciadmin.generate.ciconfig.actions import Action
from ciadmin.generate.ciconfig.projects import Project

MAIN = b"tasks:\n  - task: main\n"
RELEASE = b"tasks:\n  - task: release\n"


def git_oid(content):
    return hashlib.sha1(b"blob %d\0" % len(content) + content).hexdigest()


def tcyml_hash(content):
    return hashlib.sha256(content).hexdigest()[:10]


GIT_PROJECT = {
    "repo": "https://github.com/mozilla/example",
    "repo_type": "git",
    "trust_domain": "foo",
    "branches": [
        {"name": "main", "level": 3},
        {"name": "release/*", "level": 2},
    ],
    "features": {"taskgraph-actions": True},
}

PRIVATE_PROJECT = {
    **GIT_PROJECT,
    "features": {"taskgraph-actions": True, "github-private-repo": True},
}

HG_PROJECT = {
    "repo": "https://hg.mozilla.org/example",
    "repo_type": "hg",
    "access": "scm_level_3",
    "trust_domain": "foo",
    "branches": [{"name": "default"}],
    "features": {"gecko-actions": True, "hg-push": True},
}


@pytest.fixture
def projects(mock_ciconfig_file):
    def mocker(**projects):
        mock_ciconfig_file("projects.yml", projects)

    return mocker


@pytest.fixture
def fake_git(monkeypatch):
    """Stub the two github lookups, recording what they were asked for."""

    def mocker(oids_by_branch, blobs):
        calls = {"oids": [], "blobs": []}

        async def get_blob_oids(repo_path, missing_ok=False):
            calls["oids"].append((repo_path, missing_ok))
            return oids_by_branch

        async def get_blobs(repo_path, oids):
            calls["blobs"].append((repo_path, set(oids)))
            return {oid: blobs[oid] for oid in oids}

        monkeypatch.setattr(tcyml, "get_blob_oids", get_blob_oids)
        monkeypatch.setattr(tcyml, "get_blobs", get_blobs)
        return calls

    return mocker


# ---------------------------------------------------------------------------
# configured_branches
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "branches,expected",
    (
        pytest.param(
            [{"name": "main", "level": 3}, {"name": "release/*", "level": 2}],
            ["main", "release/*"],
            id="named-branches-and-substring-globs",
        ),
        # A bare `*` would pull in every branch in the repo.
        pytest.param(
            [{"name": "*", "level": 1}, {"name": "main", "level": 1}],
            ["main"],
            id="bare-star-dropped",
        ),
    ),
)
def test_configured_branches(branches, expected):
    project = Project(alias="example", **{**GIT_PROJECT, "branches": branches})
    assert in_tree_actions.configured_branches(project) == expected


# ---------------------------------------------------------------------------
# parse_and_hash
# ---------------------------------------------------------------------------


def test_parse_and_hash():
    parsed, digest = in_tree_actions.parse_and_hash(MAIN)
    assert parsed == {"tasks": [{"task": "main"}]}
    assert digest == tcyml_hash(MAIN)


@pytest.mark.parametrize(
    "tcy,why",
    (
        (b"", "some ancient projects have no .taskcluster.yml"),
        (b"\tnot: [valid", "not valid YAML"),
        (b"tasks:\n  $let: {}\n  in: []\n", "tasks is a dict, not a list"),
        (b"other: 1\n", "no tasks key at all"),
        (b"just a string\n", "not a mapping"),
    ),
)
def test_parse_and_hash_skips_files_we_cannot_use(tcy, why):
    assert in_tree_actions.parse_and_hash(tcy) is None, why


# ---------------------------------------------------------------------------
# hash_taskcluster_ymls
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_shared_taskcluster_yml_is_only_downloaded_once(projects, fake_git):
    """Branches sharing a `.taskcluster.yml` share its oid, so it costs one fetch."""
    projects(example=GIT_PROJECT)
    calls = fake_git(
        oids_by_branch={
            "main": git_oid(MAIN),
            "release/1": git_oid(MAIN),
            "release/2": git_oid(MAIN),
            "release/3": git_oid(RELEASE),
        },
        blobs={git_oid(MAIN): MAIN, git_oid(RELEASE): RELEASE},
    )

    hashes = await in_tree_actions.hash_taskcluster_ymls()

    # Four branches, two distinct files, one request for both of them.
    assert calls["blobs"] == [("mozilla/example", {git_oid(MAIN), git_oid(RELEASE)})]
    assert set(hashes["example"]) == {"main", "release/1", "release/2", "release/3"}
    for branch in ("main", "release/1", "release/2"):
        assert hashes["example"][branch]["hash"] == tcyml_hash(MAIN)
    assert hashes["example"]["release/3"]["hash"] == tcyml_hash(RELEASE)


@pytest.mark.asyncio
async def test_each_branch_records_its_own_level(projects, fake_git):
    projects(example=GIT_PROJECT)
    fake_git(
        oids_by_branch={"main": git_oid(MAIN), "release/1": git_oid(MAIN)},
        blobs={git_oid(MAIN): MAIN},
    )

    hashes = await in_tree_actions.hash_taskcluster_ymls()

    assert hashes["example"]["main"]["level"] == 3
    assert hashes["example"]["release/1"]["level"] == 2
    assert hashes["example"]["main"]["alias"] == "example"


@pytest.mark.asyncio
async def test_unconfigured_branches_are_ignored(projects, fake_git):
    projects(example=GIT_PROJECT)
    calls = fake_git(
        oids_by_branch={"main": git_oid(MAIN), "some-topic-branch": git_oid(RELEASE)},
        blobs={git_oid(MAIN): MAIN, git_oid(RELEASE): RELEASE},
    )

    hashes = await in_tree_actions.hash_taskcluster_ymls()

    assert set(hashes["example"]) == {"main"}
    # The unconfigured branch's file is never even asked for.
    assert calls["blobs"] == [("mozilla/example", {git_oid(MAIN)})]


@pytest.mark.asyncio
async def test_a_branch_without_a_taskcluster_yml_is_skipped(projects, fake_git):
    """A null oid is how a branch reports having no `.taskcluster.yml`."""
    projects(example=GIT_PROJECT)
    calls = fake_git(
        oids_by_branch={"main": git_oid(MAIN), "release/1": None},
        blobs={git_oid(MAIN): MAIN},
    )

    hashes = await in_tree_actions.hash_taskcluster_ymls()

    assert set(hashes["example"]) == {"main"}
    assert calls["blobs"] == [("mozilla/example", {git_oid(MAIN)})]


@pytest.mark.asyncio
async def test_an_unusable_taskcluster_yml_is_skipped(projects, fake_git):
    projects(example=GIT_PROJECT)
    fake_git(
        oids_by_branch={"main": git_oid(MAIN), "release/1": git_oid(b"nope\n")},
        blobs={git_oid(MAIN): MAIN, git_oid(b"nope\n"): b"nope\n"},
    )

    hashes = await in_tree_actions.hash_taskcluster_ymls()

    assert set(hashes["example"]) == {"main"}


@pytest.mark.asyncio
async def test_a_project_with_no_usable_branches_still_gets_an_entry(
    projects, fake_git
):
    """`update_resources` looks every project up by alias."""
    projects(example=GIT_PROJECT)
    fake_git(oids_by_branch={"release/1": None}, blobs={})

    assert await in_tree_actions.hash_taskcluster_ymls() == {"example": {}}


@pytest.mark.asyncio
async def test_projects_without_actions_are_left_out(projects, fake_git):
    projects(
        example=GIT_PROJECT,
        no_actions={**GIT_PROJECT, "features": {}},
    )
    fake_git(oids_by_branch={"main": git_oid(MAIN)}, blobs={git_oid(MAIN): MAIN})

    hashes = await in_tree_actions.hash_taskcluster_ymls()

    assert set(hashes) == {"example"}


# ---------------------------------------------------------------------------
# hash_taskcluster_ymls, hg projects
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hg_project(projects, monkeypatch):
    """An hg repo has the one branch, fetched over hg's own API."""
    projects(example=HG_PROJECT)
    asked = []

    async def get(repo_path, repo_type="hg", **kwargs):
        asked.append((repo_path, repo_type, kwargs))
        return MAIN

    monkeypatch.setattr(tcyml, "get", get)

    hashes = await in_tree_actions.hash_taskcluster_ymls()

    # No revision override, so `tcyml.get` resolves the hg "default" branch,
    # which is what the per-branch call it replaced worked out to.
    assert asked == [("https://hg.mozilla.org/example", "hg", {})]
    assert hashes["example"]["default"]["hash"] == tcyml_hash(MAIN)
    assert hashes["example"]["default"]["level"] == 3


@pytest.mark.asyncio
async def test_hg_project_without_a_taskcluster_yml(projects, monkeypatch):
    """A 404 means the project moved the file away to disable Taskcluster."""
    projects(example=HG_PROJECT)

    async def get(repo_path, repo_type="hg", **kwargs):
        raise aiohttp.ClientResponseError(MagicMock(), MagicMock(), status=404)

    monkeypatch.setattr(tcyml, "get", get)

    assert await in_tree_actions.hash_taskcluster_ymls() == {"example": {}}


@pytest.mark.asyncio
async def test_hg_project_propagates_other_errors(projects, monkeypatch):
    projects(example=HG_PROJECT)

    async def get(repo_path, repo_type="hg", **kwargs):
        raise aiohttp.ClientResponseError(MagicMock(), MagicMock(), status=500)

    monkeypatch.setattr(tcyml, "get", get)

    with pytest.raises(aiohttp.ClientResponseError):
        await in_tree_actions.hash_taskcluster_ymls()


@pytest.mark.asyncio
async def test_an_unsupported_repo_type_is_an_error(projects, monkeypatch):
    projects(example={**GIT_PROJECT, "repo_type": "svn"})

    with pytest.raises(Exception, match="unsupported repo type svn"):
        await in_tree_actions.hash_taskcluster_ymls()


@pytest.mark.asyncio
async def test_a_github_failure_aborts_the_whole_run(projects, monkeypatch):
    """Half a picture of the hooks would delete the ones we failed to see."""
    projects(example=GIT_PROJECT)

    async def get_blob_oids(repo_path, missing_ok=False):
        raise RuntimeError("GraphQL query failed")

    monkeypatch.setattr(tcyml, "get_blob_oids", get_blob_oids)

    with pytest.raises(RuntimeError, match="GraphQL query failed"):
        await in_tree_actions.hash_taskcluster_ymls()


@pytest.mark.asyncio
async def test_a_private_repo_without_a_token_is_skipped(
    projects, fake_git, monkeypatch, capsys
):
    """The fallback client cannot read it, so github is not asked at all."""
    projects(example=PRIVATE_PROJECT)
    calls = fake_git({"main": git_oid(MAIN)}, {git_oid(MAIN): MAIN})

    async def has_repo_token(repo_path):
        return False

    monkeypatch.setattr(in_tree_actions.github, "has_repo_token", has_repo_token)

    assert await in_tree_actions.hash_taskcluster_ymls() == {"example": {}}
    assert calls["oids"] == []
    assert "No github token" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_a_private_repo_with_a_token_is_fetched(projects, fake_git, monkeypatch):
    """With a token the repo is read, and github decides whether it is visible."""
    projects(example=PRIVATE_PROJECT)
    calls = fake_git({"main": git_oid(MAIN)}, {git_oid(MAIN): MAIN})

    async def has_repo_token(repo_path):
        return True

    monkeypatch.setattr(in_tree_actions.github, "has_repo_token", has_repo_token)

    hashes = await in_tree_actions.hash_taskcluster_ymls()

    assert "main" in hashes["example"]
    assert calls["oids"] == [("mozilla/example", True)]


# ---------------------------------------------------------------------------
# invalidates_hooks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invalidates_hooks(projects):
    """A configured branch of a configured repo, and the near misses"""
    projects(example=GIT_PROJECT)

    assert await in_tree_actions.invalidates_hooks("mozilla/example", "main")
    assert await in_tree_actions.invalidates_hooks("mozilla/example", "release/1")
    # projects.yml spells one repository `Firefox-AI/firefox-prototypes`, so
    # the push and the config can disagree on case.
    assert await in_tree_actions.invalidates_hooks("Mozilla/Example", "main")

    assert not await in_tree_actions.invalidates_hooks("octocat/hello-world", "main")
    # The repo is configured, but no hook comes from this branch, so a deploy
    # triggered by it would change nothing.
    assert not await in_tree_actions.invalidates_hooks("mozilla/example", "some-topic")


@pytest.mark.asyncio
async def test_invalidates_hooks_ignores_trailing_slash(projects):
    projects(example={**GIT_PROJECT, "repo": "https://github.com/mozilla/example/"})
    assert await in_tree_actions.invalidates_hooks("mozilla/example", "main")


@pytest.mark.asyncio
async def test_invalidates_hooks_ignores_projects_we_do_not_hash(projects):
    """A globbed repo names no single repository to fetch a tcyml from."""
    projects(example={**GIT_PROJECT, "repo": "https://github.com/mozilla/*"})
    assert not await in_tree_actions.invalidates_hooks("mozilla/example", "main")


@pytest.mark.asyncio
async def test_invalidates_hooks_covers_private_repos(projects):
    """A private repo is hashed like any other, so a push to it matters."""
    projects(example=PRIVATE_PROJECT)
    assert await in_tree_actions.invalidates_hooks("mozilla/example", "main")


@pytest.mark.asyncio
async def test_invalidates_hooks_ignores_hg_projects(projects):
    """The pulse message only ever describes a github push."""
    projects(example={**HG_PROJECT, "repo": "https://hg.mozilla.org/mozilla/example"})
    assert not await in_tree_actions.invalidates_hooks("mozilla/example", "default")


@pytest.mark.asyncio
async def test_invalidates_hooks_ignores_a_bare_star(projects):
    projects(
        example={
            **GIT_PROJECT,
            "branches": [{"name": "*", "level": 1}, {"name": "main", "level": 1}],
        }
    )
    assert await in_tree_actions.invalidates_hooks("mozilla/example", "main")
    assert not await in_tree_actions.invalidates_hooks("mozilla/example", "some-topic")


# ---------------------------------------------------------------------------
# make_hooks
# ---------------------------------------------------------------------------


def entry(content, level):
    return {"parsed": {"tasks": [content]}, "hash": tcyml_hash(content), "level": level}


@pytest.mark.parametrize(
    "features,expected",
    (
        pytest.param(
            {},
            [
                f"in-tree-action-1-generic/{tcyml_hash(MAIN)}",
                f"in-tree-action-1-generic/{tcyml_hash(RELEASE)}",
                f"in-tree-action-3-generic/{tcyml_hash(MAIN)}",
            ],
            id="no-pr-actions",
        ),
        pytest.param(
            {"pr-actions": True},
            [
                f"in-tree-action-1-generic/{tcyml_hash(MAIN)}",
                f"in-tree-action-1-generic/{tcyml_hash(RELEASE)}",
                f"in-tree-action-3-generic/{tcyml_hash(MAIN)}",
                f"in-tree-pr-action-1-generic/{tcyml_hash(MAIN)}",
                f"in-tree-pr-action-1-generic/{tcyml_hash(RELEASE)}",
            ],
            id="pr-actions",
        ),
    ),
)
def test_make_hooks(set_environment, features, expected):
    """One hook per distinct hash at or below each branch's level, per action
    in the project's trust domain."""
    example = Project(
        alias="example",
        **{
            **GIT_PROJECT,
            "features": {**GIT_PROJECT["features"], **features},
        },
    )
    actions = [
        Action(trust_domain="foo", level=1, action_perm="generic"),
        Action(trust_domain="foo", level=3, action_perm="generic"),
        Action(trust_domain="bar", level=1, action_perm="generic"),
    ]
    hashed_tcymls = {
        "example": {
            "main": entry(MAIN, 3),
            "release/2": entry(MAIN, 2),
            "release/1": entry(RELEASE, 2),
        }
    }

    with set_environment("firefoxci"):
        hooks = in_tree_actions.make_hooks(actions, [example], hashed_tcymls)
        assert sorted(h.hookId for h in hooks) == expected


# ---------------------------------------------------------------------------
# hook retention
# ---------------------------------------------------------------------------

TODAY = datetime.date(2026, 12, 6)
CURRENT_DESCRIPTION = (
    "Action task generic at level 1, with `.taskcluster.yml` hash abc."
)
HISTORICAL_NOTE = "This hook is no longer current and is kept for historical purposes."
MIN_DAYS = in_tree_actions.HOOK_MIN_RETENTION_TIME.days
MAX_DAYS = in_tree_actions.HOOK_MAX_RETENTION_TIME.days
NEVER_FIRED = {"lastFire": {"result": "no-fire"}}


def api_hook(hook_group_id, hook_id, description=CURRENT_DESCRIPTION):
    return {
        "hookGroupId": hook_group_id,
        "hookId": hook_id,
        "metadata": {
            "name": f"{hook_group_id}/{hook_id}",
            "description": description,
            "owner": "taskcluster-notifications@mozilla.com",
            "emailOnError": True,
        },
        "schedule": [],
        "bindings": [],
        "task": {},
        "triggerSchema": {},
    }


def days_ago(days, today=TODAY):
    return today - datetime.timedelta(days=days)


def timestamp(date):
    return f"{date}T12:00:00.000Z"


def fired(days, today=TODAY):
    return {"lastFire": {"result": "success", "time": timestamp(days_ago(days, today))}}


def audit_entry(action_type, date, entity_id="project-foo/hook"):
    return {
        "clientId": "project/releng/fxci-config/apply",
        "actionType": action_type,
        "created": timestamp(date),
        "entityId": entity_id,
        "entityType": "hook",
    }


@pytest.mark.parametrize(
    "created_days_ago,status,expected",
    (
        pytest.param(0, NEVER_FIRED, True, id="created-today-never-fired"),
        pytest.param(0, {}, True, id="created-today-no-status"),
        pytest.param(MIN_DAYS, NEVER_FIRED, True, id="within-min-retention"),
        pytest.param(MIN_DAYS + 1, NEVER_FIRED, False, id="past-min-retention"),
        pytest.param(None, NEVER_FIRED, False, id="no-creation-date-never-fired"),
        pytest.param(None, fired(MAX_DAYS), True, id="fired-within-max-retention"),
        pytest.param(None, fired(MAX_DAYS + 1), False, id="fired-past-max-retention"),
        pytest.param(
            MIN_DAYS + 1, fired(1), True, id="past-min-retention-fired-recently"
        ),
        pytest.param(
            MIN_DAYS,
            fired(MAX_DAYS + 1),
            True,
            id="within-min-retention-fired-long-ago",
        ),
    ),
)
def test_should_retain_hook(created_days_ago, status, expected):
    created_on = None if created_days_ago is None else days_ago(created_days_ago)
    assert in_tree_actions.should_retain_hook(status, created_on, TODAY) is expected


class FakeAuth:
    def __init__(self, pages=None, error=None):
        self.pages = pages or {}
        self.error = error
        self.calls = []

    async def getEntityHistory(self, entity_type, entity_id, paginationHandler):
        self.calls.append((entity_type, entity_id))
        if self.error:
            raise self.error
        for page in self.pages.get(entity_id, [{"auditHistory": []}]):
            paginationHandler(page)


@pytest.mark.asyncio
async def test_hook_created_on_uses_latest_creation_across_pages(set_environment):
    entity_id = "project-foo/in-tree-action-1-generic/abc"
    auth = FakeAuth(
        {
            entity_id: [
                {
                    "auditHistory": [
                        audit_entry("created", days_ago(20)),
                        audit_entry("deleted", days_ago(10)),
                    ],
                    "continuationToken": "next",
                },
                {
                    "auditHistory": [
                        audit_entry("created", days_ago(5)),
                        audit_entry("updated", days_ago(1)),
                    ]
                },
            ]
        }
    )
    with set_environment("firefoxci"):
        hook = Hook.from_api(api_hook("project-foo", "in-tree-action-1-generic/abc"))
    assert await in_tree_actions.hook_created_on(auth, hook) == days_ago(5)
    assert auth.calls == [("hook", entity_id)]


@pytest.mark.asyncio
async def test_hook_created_on_without_a_creation_event(set_environment):
    entity_id = "project-foo/in-tree-action-1-generic/abc"
    auth = FakeAuth(
        {entity_id: [{"auditHistory": [audit_entry("updated", days_ago(1))]}]}
    )
    with set_environment("firefoxci"):
        hook = Hook.from_api(api_hook("project-foo", "in-tree-action-1-generic/abc"))
    assert await in_tree_actions.hook_created_on(auth, hook) is None


class FakeHooks:
    def __init__(self, hooks, statuses):
        self.hooks = hooks
        self.statuses = statuses

    async def listHooks(self, hook_group_id):
        if hook_group_id not in self.hooks:
            raise TaskclusterRestFailure("not found", None, status_code=404)
        return {"hooks": self.hooks[hook_group_id]}

    async def getHookStatus(self, hook_group_id, hook_id):
        return self.statuses.get(f"{hook_group_id}/{hook_id}", NEVER_FIRED)


@pytest.fixture
def run_update_resources(set_environment, projects, mock_ciconfig_file, monkeypatch):
    projects(example=GIT_PROJECT)
    mock_ciconfig_file(
        "actions.yml",
        [{"trust_domain": "foo", "levels": [1], "action_perms": ["generic"]}],
    )

    async def hash_taskcluster_ymls():
        return {"example": {"main": {**entry(MAIN, 3), "alias": "example"}}}

    monkeypatch.setattr(in_tree_actions, "hash_taskcluster_ymls", hash_taskcluster_ymls)
    monkeypatch.setattr(in_tree_actions, "aiohttp_session", lambda: None)

    async def run(fake_hooks, fake_auth):
        monkeypatch.setattr(in_tree_actions, "Hooks", lambda *a, **kw: fake_hooks)
        monkeypatch.setattr(in_tree_actions, "Auth", lambda *a, **kw: fake_auth)
        with set_environment("firefoxci"):
            resources = Resources(managed=in_tree_actions.managed)
            await in_tree_actions.update_resources(resources)
            return {r.hookId: r for r in resources if isinstance(r, Hook)}

    return run


@pytest.mark.asyncio
async def test_update_resources_retires_action_hooks(run_update_resources):
    today = datetime.date.today()
    current = tcyml_hash(MAIN)

    def created(hook_id, days):
        entity_id = f"project-foo/{hook_id}"
        return {
            entity_id: [
                {"auditHistory": [audit_entry("created", days_ago(days, today))]}
            ]
        }

    fake_hooks = FakeHooks(
        {
            "project-foo": [
                api_hook("project-foo", f"in-tree-action-1-generic/{current}"),
                api_hook("project-foo", "in-tree-action-1-generic/new"),
                api_hook("project-foo", "in-tree-action-1-generic/expired"),
                api_hook(
                    "project-foo",
                    "in-tree-action-1-generic/fired",
                    f"{CURRENT_DESCRIPTION}\n\n{HISTORICAL_NOTE}",
                ),
                api_hook("project-foo", "some-other-hook"),
            ]
        },
        {"project-foo/in-tree-action-1-generic/fired": fired(0, today)},
    )
    fake_auth = FakeAuth(
        {
            **created("in-tree-action-1-generic/new", 1),
            **created("in-tree-action-1-generic/expired", MIN_DAYS + 1),
        }
    )

    hooks = await run_update_resources(fake_hooks, fake_auth)

    assert sorted(hooks) == [
        f"in-tree-action-1-generic/{current}",
        "in-tree-action-1-generic/fired",
        "in-tree-action-1-generic/new",
    ]
    for hook_id in ("new", "fired"):
        description = hooks[f"in-tree-action-1-generic/{hook_id}"].description
        assert description.endswith(HISTORICAL_NOTE)
        assert description.count("no longer current") == 1
    assert (
        "no longer current"
        not in hooks[f"in-tree-action-1-generic/{current}"].description
    )


@pytest.mark.asyncio
async def test_update_resources_keeps_hooks_without_audit_history_access(
    run_update_resources, capsys
):
    fake_hooks = FakeHooks(
        {
            "project-foo": [
                api_hook("project-foo", "in-tree-action-1-generic/one"),
                api_hook("project-foo", "in-tree-action-1-generic/two"),
            ]
        },
        {},
    )
    fake_auth = FakeAuth(
        error=TaskclusterRestFailure("insufficient scopes", None, status_code=403)
    )

    hooks = await run_update_resources(fake_hooks, fake_auth)

    assert "in-tree-action-1-generic/one" in hooks
    assert "in-tree-action-1-generic/two" in hooks
    assert len(fake_auth.calls) == 1
    assert capsys.readouterr().err.count("auth:audit-history:hook") == 1


@pytest.mark.asyncio
async def test_update_resources_propagates_other_audit_history_errors(
    run_update_resources,
):
    fake_hooks = FakeHooks(
        {"project-foo": [api_hook("project-foo", "in-tree-action-1-generic/one")]},
        {},
    )
    fake_auth = FakeAuth(
        error=TaskclusterRestFailure("server error", None, status_code=500)
    )

    with pytest.raises(TaskclusterRestFailure):
        await run_update_resources(fake_hooks, fake_auth)
