# This Source Code Form is subject to the terms of the Mozilla Public License,
# v. 2.0. If a copy of the MPL was not distributed with this file, You can
# obtain one at http://mozilla.org/MPL/2.0/.

import asyncio
import datetime
import hashlib
import sys
import textwrap

import aiohttp
import yaml
from taskcluster import optionsFromEnvironment
from taskcluster.aio import Auth, Hooks
from taskcluster.exceptions import TaskclusterRestFailure
from tcadmin.resources import Hook, Role
from tcadmin.util.matchlist import Match, MatchList
from tcadmin.util.scopes import normalizeScopes
from tcadmin.util.sessions import aiohttp_session

from ciadmin.util import github
from ciadmin.util.matching import glob_match

from . import tcyml
from .ciconfig.actions import Action
from .ciconfig.projects import Project

# Any existing hooks that no longer correspond to active .taskcluster.yml files
# will be kept around for a period of time. Hooks that were never used will be
# kept around for a short amount of time after they were created. This guards
# against someone, eg: pushing to Try or opening a pull request after they are
# no longer being generated. Hooks that have been fired will be kept around for
# a longer period of time. This ensures that any "popular" hooks stick around,
# for example to support try jobs run against old revisions.
HOOK_MIN_RETENTION_TIME = datetime.timedelta(days=7)
HOOK_MAX_RETENTION_TIME = datetime.timedelta(days=60)

# The `in-tree-action`/`in-tree-pr-action` suffix keeps these namespaces from
# overlapping other generators' hooks, so `--resources hooks` no longer
# treats them as deletions -- but they're still excluded from external
# systems' namespaces (e.g. project-fuzzing) like the other broad-pattern
# generators.
managed = MatchList(
    [
        Match(
            "Hook=project-.*/in-tree-action-.*",
            excludes=["Hook=project-fuzzing/.*"],
        ),
        Match(
            "Role=hook-id:project-.*/in-tree-action-.*",
            excludes=["Role=hook-id:project-fuzzing/.*"],
        ),
        Match(
            "Hook=project-.*/in-tree-pr-action-.*",
            excludes=["Hook=project-fuzzing/.*"],
        ),
        Match(
            "Role=hook-id:project-.*/in-tree-pr-action-.*",
            excludes=["Role=hook-id:project-fuzzing/.*"],
        ),
    ]
)


def supports_actions(project):
    return project.feature("gecko-actions") or project.feature("taskgraph-actions")


def should_hash(project):
    if project.feature("gecko-actions"):
        if not project.feature("hg-push") and not project.feature("taskgraph-cron"):
            return False
        if project.is_try:
            return False
        return True
    elif project.feature("taskgraph-actions"):
        # globbed projects (those with "*" in p.repo) could theoretically
        # support in tree actions if we looked up the full repository
        # list matching the glob. it's probably not worth doing though.
        if "*" in project.repo:
            return False
        return True
    else:
        return False


def configured_branches(project):
    """The branch names, possibly globbed, that `project` generates actions for."""
    # A bare "*" is ignored; honouring it could mean fetching 100s or 1000s
    # of tcymls and generating hooks for them. Substring globs such as
    # `release/*` are still supported.
    return [b.name for b in project.branches if b.name != "*"]


async def invalidates_hooks(repo_path, branch):
    """Whether an action hook is generated from this branch's `.taskcluster.yml`."""
    projects = await Project.fetch_all()
    return any(
        p.repo_type == "git"
        and p.repo_path.rstrip("/").lower() == repo_path.lower()
        and should_hash(p)
        and glob_match(configured_branches(p), branch)
        for p in projects
    )


def parse_and_hash(tcy):
    """
    Parse a `.taskcluster.yml` and hash it, returning (parsed, hash).

    Returns None for the files we can't generate action hooks from, which is
    every shape other than `{tasks: [..]}`.
    """
    # some ancient projects have no .taskcluster.yml
    if not tcy:
        return None

    # some old projects have .taskcluster.yml's that are not valid YAML
    # (back in the day, mozilla-taskcluster used mustache to templatize
    # the text before parsing it..). Ignore those projects.
    try:
        parsed = yaml.safe_load(tcy)
    except Exception:
        return None

    # some slightly less old projects have
    # {tasks: $let: .., in: [..]} instead of the expected
    # {tasks: [{$let: .., in: ..}]}.  Those can be ignored too.
    if not isinstance(parsed, dict) or not isinstance(parsed.get("tasks"), list):
        return None

    # hash the value of this .taskcluster.yml.  Note that this must match the
    # hashing in taskgraph/actions/registry.py
    return parsed, hashlib.sha256(tcy).hexdigest()[:10]


async def hash_taskcluster_ymls():
    """
    Download and hash .taskcluster.yml from every project repository.  Returns
    {alias: {branch: (parsed content, hash)}}.
    """
    projects = await Project.fetch_all()
    tcyml_projects = list(filter(should_hash, projects))
    rv = {p.alias: {} for p in tcyml_projects}

    # `return_exceptions` is set to False to ensure any errors fetching
    # tcymls are bubbled up. Any issue retrieving them will result in
    # incomplete action hook generation, and attempts to generate or deploy
    # changes should be aborted because of this.
    await asyncio.gather(
        *(_hash_project_ymls(p, rv[p.alias]) for p in tcyml_projects),
        return_exceptions=False,
    )
    return rv


async def _hash_project_ymls(project, hashes):
    """Fill `hashes` with {branch: (parsed content, hash)} for one project."""

    def record(branch, parsed):
        """Add a `parse_and_hash` result to `hashes`, unless it came back None."""
        if parsed is not None:
            hashes[branch] = hashed_tcyml(project, branch, parsed)

    if project.repo_type == "hg":
        # An hg project has the one branch, so there is nothing to index.
        if not glob_match(configured_branches(project), "default"):
            return
        try:
            tcy = await tcyml.get(project.repo, repo_type="hg")
        except aiohttp.ClientResponseError as e:
            # .taskcluster.yml doesn't exist. This can happen if a project
            # owner moves it away to disable Taskcluster.
            if e.status == 404:
                return
            raise e
        record("default", parse_and_hash(tcy))
        return

    if project.repo_type != "git":
        raise Exception(
            f"unsupported repo type {project.repo_type} for {project.alias}"
        )

    configured = configured_branches(project)
    private = project.feature("github-private-repo")
    if private and not await github.has_repo_token(project.repo_path):
        # The fallback client cannot read it, so asking github would only
        # turn a missing token into a generic not-found error.
        print(
            f"No github token for the private repository {project.repo_path}. "
            "Its action hooks are missing from this run.",
            file=sys.stderr,
        )
        return
    # A private repo the token cannot see answers as though it were not there,
    # which is a run that generates no hooks rather than a broken configuration.
    all_oids = await tcyml.get_blob_oids(project.repo_path, missing_ok=private)
    # A branch with no `.taskcluster.yml` has no oid, and needs no fetching --
    # the same case the git path used to handle as a 404.
    oids = {
        branch: oid
        for branch, oid in all_oids.items()
        if oid and glob_match(configured, branch)
    }

    blobs = await tcyml.get_blobs(project.repo_path, set(oids.values()))
    # Branches sharing an oid share a file, so each distinct one is parsed and
    # hashed a single time no matter how many branches carry it.
    by_oid = {oid: parse_and_hash(tcy) for oid, tcy in blobs.items()}
    for branch, oid in oids.items():
        record(branch, by_oid[oid])


def hashed_tcyml(project, branch, parsed):
    """The `hash_taskcluster_ymls` entry for a `parse_and_hash` result."""
    content, tcyml_hash = parsed
    return {
        "parsed": content,
        "hash": tcyml_hash,
        "level": project.get_branch(branch).level,
        "alias": project.alias,
    }


def make_hook(action, tcyml_content, tcyml_hash, projects, pr=False):
    hookGroupId = f"project-{action.trust_domain}"
    hookId = "in-tree-{}action-{}-{}/{}".format(
        "pr-" if pr else "", action.level, action.action_perm, tcyml_hash
    )

    # making matching project list for description field

    matching_projects = []
    for key in sorted(projects):
        project = projects[key]
        for branch in sorted(project):
            if project[branch]["hash"] == tcyml_hash and str(action.level) == str(
                project[branch]["level"]
            ):
                matching_projects.append(f"{key}, branch: '{branch}'")

    # schema-generation utilities

    def obj(_description=None, *, optional=(), **properties):
        schema = {
            "type": "object",
            "additionalProperties": False,
            "required": sorted(properties.keys() - optional),
            "properties": properties,
        }
        if _description:
            schema["description"] = _description
        return schema

    def prop(description, type="string", **extra):
        return dict(description=description, type=type, **extra)

    # The triggerSchema describes the input to the hook. This is provided by
    # the hookPayload template in the actions.json file generated in-tree, and
    # is divided nicely into information from the decision task and information
    # about the user's action request.
    trigger_schema = obj(
        textwrap.dedent(
            """Information required to trigger this hook.  This is provided by the
            `hookPayload` template in the `actions.json` file generated in-tree."""
        ),
        decision=obj(
            textwrap.dedent(
                """Information provided by the decision task; this is usually baked into
            `actions.json`, although any value could be supplied in a direct call to
            `hooks.triggerHook`."""
            ),
            action=obj(
                "Information about the action to perform",
                name=prop("action name"),
                title=prop("action title"),
                description=prop("action description"),
                taskGroupId=prop("taskGroupId of the decision task"),
                cb_name=prop("name of the in-tree callback function"),
                symbol=prop("treeherder symbol"),
            ),
            push=obj(
                "Information about the push that created the decision task",
                owner=prop("user who made the original push"),
                revision=prop("revision of the original push"),
                base_revision=prop("revision before the push occurred"),
                pushlog_id=prop("Mercurial pushlog ID of the original push"),
                branch=prop("branch revision of original push is from"),
                base_branch=prop("branch this pull request is based on, if applicable"),
                # TODO Make "base_revision" mandatory once all repositories are
                # on taskgraph 3.0+
                optional={"base_revision", "branch", "base_branch"},
            ),
            repository=obj(
                "Information about the repository where the push occurred",
                url=prop("repository URL (without trailing slash)", pattern="[^/]$"),
                project=prop('repository project name (also known as "alias")'),
                level=prop("repository SCM level"),
                base_url=prop(
                    "repository URL to use when checking scopes for this action"
                ),
                optional={"base_url"},
            ),
            parameters={
                "type": "object",
                "description": "decision task parameters",
                "additionalProperties": True,
            },
            optional={"parameters"},
        ),
        user=obj(
            "Information provided by the user or user interface",
            input=action.input_schema,
            taskId={
                "anyOf": [
                    prop("taskId of the task on which this action was activated"),
                    {
                        "const": None,
                        "description": "null when the action is activated for "
                        "a taskGroup",
                    },
                ]
            },
            taskGroupId=prop("taskGroupId on which this task was activated"),
        ),
    )

    if pr:
        scope_repo_location = "payload.decision.repository.base_url"
    else:
        scope_repo_location = "payload.decision.repository.url"

    # Given a JSON-e context value `payload` matching the above trigger schema,
    # as well as the `taskId` provided by the hooks service (giving the taskId
    # of the new task), the following JSON-e template rearranges the provided
    # values and supplies them as context to an embedded `.taskclsuter.yml`.
    # This context format is what `.taskcluster.yml` expects, and is based on
    # that provided by mozilla-taskcluster.

    # If this changes, we likely also need to change the corresponding logic in
    # scriptworker.cot.verify._wrap_action_hook_with_let
    # https://github.com/mozilla-releng/scriptworker/search?q=_wrap_action_hook_with_let
    task = {
        "$let": {
            "tasks_for": "{}action".format("pr-" if pr else ""),
            "action": {
                "name": "${payload.decision.action.name}",
                "title": "${payload.decision.action.title}",
                "description": "${payload.decision.action.description}",
                "taskGroupId": "${payload.decision.action.taskGroupId}",
                "symbol": "${payload.decision.action.symbol}",
                "cb_name": "${payload.decision.action.cb_name}",
                # Calculated repo_scope.  This is based on user input (the repository),
                # but the hooks service checks that this is satisfied by the
                # `hook-id:<hookGroupId>/<hookId>` role, which is set up above to only
                # contain scopes for repositories at this level. Note that the
                # action_perm is *not* based on user input, but is fixed in the
                # hookPayload template.  We would like to get rid of this parameter and
                # calculate it directly in .taskcluster.yml, once all the other work
                # for actions-as-hooks has finished
                "repo_scope": "assume:repo:"
                "${" + scope_repo_location + "[8:]}:action:" + action.action_perm,
                "action_perm": action.action_perm,
            },
            # remaining sections are copied en masse from the hook payload
            "push": {"$eval": "payload.decision.push"},
            "repository": {"$eval": "payload.decision.repository"},
            "input": {"$eval": "payload.user.input"},
            "parameters": {"$eval": "payload.decision['parameters']"},
            # taskId and taskGroupId represent the task and/or task group
            # the user has targetted with this action
            "taskId": {"$eval": "payload.user.taskId"},
            "taskGroupId": {"$eval": "payload.user.taskGroupId"},
            # the hooks service provides the taskId that it will use for
            # the resulting action task
            "ownTaskId": {"$eval": "taskId"},
        },
        "in": tcyml_content["tasks"][0],
    }

    return Hook(
        hookGroupId=hookGroupId,
        hookId=hookId,
        name=f"{hookGroupId}/{hookId}",
        description=textwrap.dedent(
            """\
            {}ction task {} at level {}, with `.taskcluster.yml` hash {}.

            For (project, branch) combinations:
            {}

            This hook is fired in response to actions defined in a
            Gecko decision task's `actions.json`.
            """
        ).format(
            "PR a" if pr else "A",
            action.action_perm,
            action.level,
            tcyml_hash,
            "\n".join(matching_projects),
        ),
        owner="taskcluster-notifications@mozilla.com",
        emailOnError=True,
        schedule=[],
        bindings=[],
        task=task,
        triggerSchema=trigger_schema,
    )


def should_retain_hook(hook_status, created_on, today):
    # If the hook is still within the minimum retention period we obviously
    # retain it.
    if created_on is not None and today - created_on <= HOOK_MIN_RETENTION_TIME:
        return True

    last_fire = hook_status.get("lastFire", {}).get("time")
    # If it's outside of that period, and hasn't been fired, lose it.
    if last_fire is None:
        return False

    # If it hasn't been fired since the maximum retention time, lose it.
    last = datetime.datetime.fromisoformat(last_fire).date()
    return today - last <= HOOK_MAX_RETENTION_TIME


async def hook_created_on(auth, hook):
    created = []

    def handler(response):
        created.extend(
            datetime.datetime.fromisoformat(entry["created"]).date()
            for entry in response["auditHistory"]
            if entry["actionType"] == "created"
        )

    await auth.getEntityHistory(
        "hook", f"{hook.hookGroupId}/{hook.hookId}", paginationHandler=handler
    )
    return max(created, default=None)


def make_hooks(actions, projects, hashed_tcymls):
    """
    Yield the action hooks for every `.taskcluster.yml` in `hashed_tcymls`, as
    returned by `hash_taskcluster_ymls`.
    """
    by_alias = {p.alias: p for p in projects}
    for action in actions:
        # gather the hashes at the action's level or higher
        hooks_to_make = {}  # {hash: content}, for uniqueness
        for alias, branches in hashed_tcymls.items():
            if by_alias[alias].trust_domain != action.trust_domain:
                continue
            for entry in branches.values():
                if entry["level"] >= action.level:
                    hooks_to_make[entry["hash"]] = entry["parsed"]

        pr_actions = action.level == 1 and any(
            p.feature("pr-actions")
            for p in projects
            if p.trust_domain == action.trust_domain
        )
        for hash, content in hooks_to_make.items():
            yield make_hook(action, content, hash, hashed_tcymls)
            if pr_actions:
                yield make_hook(action, content, hash, hashed_tcymls, True)


async def update_resources(resources):
    """
    Manage the hooks and accompanying hook-id:.. roles for in-tree actions.
    """
    hashed_tcymls = await hash_taskcluster_ymls()
    actions = await Action.fetch_all()
    projects = [p for p in await Project.fetch_all() if supports_actions(p)]

    # Manage the in-tree-action hooks/roles across *all* trust domains (not just
    # the ones currently in actions.yml) so hooks left behind by a removed trust
    # domain are still cleaned up.
    trust_domains = set(action.trust_domain for action in actions)

    projects_by_level_and_trust_domain = {}
    for project in projects:
        for branch in project.branches:
            # Every branch of a project shares its `repo:...:action:<perm>`
            # role, which grants.py mints at the project's level. A lower
            # level branch would put that role behind a lower level action
            # hook, so actions on such branches are not supported.
            if branch.level < project.level:
                continue
            projects_by_level_and_trust_domain.setdefault(
                (project.trust_domain, branch.level), []
            ).append(project)

    # generate the hooks themselves
    added_hooks = set()
    for hook in make_hooks(actions, projects, hashed_tcymls):
        resources.add(hook)
        added_hooks.add(hook.id)

    # and the corresponding hook-id roles
    for action in actions:
        # use a single, star-suffixed role for all hashed versions of a hook
        role = Role(
            roleId=f"hook-id:project-{action.trust_domain}/in-tree-action-{action.level}-{action.action_perm}/*",
            description=f"Scopes associated with {action.trust_domain} action `{action.action_perm}` "
            f"on each repo at level {action.level}",
            scopes=normalizeScopes(
                [
                    f"assume:{p.role_prefix}:action:{action.action_perm}"
                    for p in projects_by_level_and_trust_domain.get(
                        (action.trust_domain, action.level), []
                    )
                ]
            ),
        )
        resources.add(role)
        if action.level == 1 and any(
            p.feature("pr-actions")
            for p in projects
            if p.trust_domain == action.trust_domain
        ):
            role = Role(
                roleId=f"hook-id:project-{action.trust_domain}/in-tree-pr-action-{action.level}-{action.action_perm}/*",
                description=f"Scopes associated with {action.trust_domain} PR action `{action.action_perm}` "
                f"on each repo at level {action.level}",
                scopes=normalizeScopes(
                    [
                        f"assume:{p.role_prefix}:pr-action:{action.action_perm}"
                        for p in projects
                        if p.feature("pr-actions")
                        and p.trust_domain == action.trust_domain
                    ]
                ),
            )
            resources.add(role)

    # download all existing hooks and check the last time they were used
    today = datetime.date.today()
    hooks = Hooks(optionsFromEnvironment(), session=aiohttp_session())
    auth = Auth(optionsFromEnvironment(), session=aiohttp_session())
    can_read_audit_history = True
    interesting = MatchList(
        pattern
        for trust_domain in trust_domains
        for pattern in (
            f"Hook=project-{trust_domain}/in-tree-action-.*",
            f"Hook=project-{trust_domain}/in-tree-pr-action-.*",
        )
    )
    for trust_domain in trust_domains:
        hookGroupId = f"project-{trust_domain}"
        try:
            res = await hooks.listHooks(hookGroupId)
        except TaskclusterRestFailure as e:
            if e.status_code != 404:
                raise e
            # if the group doesn't exist, that's OK, it just means there are no hooks.
            continue

        for hook in res["hooks"]:
            hook = Hook.from_api(hook)
            # ignore if this is not an in-tree-action hook
            if not interesting.matches(hook.id):
                continue

            # ignore if we've already generated this hook
            if hook.id in added_hooks:
                continue

            hookStatus = await hooks.getHookStatus(hook.hookGroupId, hook.hookId)
            created_on = today
            # For real deploys we should always be able to read hook history,
            # but it may not be the case in some contexts, eg: local generation.
            # Regardless, the safe thing to do when unable to read hook history
            # is save everything.
            if can_read_audit_history:
                try:
                    created_on = await hook_created_on(auth, hook)
                except TaskclusterRestFailure as e:
                    if e.status_code != 403:
                        raise
                    can_read_audit_history = False
                    print(
                        "Cannot read hook audit history (auth:audit-history:hook); "
                        "keeping every in-tree action hook that is no longer "
                        "generated.",
                        file=sys.stderr,
                    )
            if not should_retain_hook(hookStatus, created_on, today):
                continue

            # we want to keep this hook, so we add it to the "generated"
            # resources, ensuring it does not get deleted.
            if "for historical purposes" not in hook.description:
                description = (
                    hook.description
                    + "\n\nThis hook is no longer current and is kept for "
                    "historical purposes."
                )
                hook = hook.evolve(description=description)
            resources.add(hook)
