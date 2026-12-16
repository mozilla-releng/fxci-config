# This Source Code Form is subject to the terms of the Mozilla Public License,
# v. 2.0. If a copy of the MPL was not distributed with this file, You can
# obtain one at http://mozilla.org/MPL/2.0/.

import itertools
import string

from tcadmin.resources import Role
from tcadmin.util.matchlist import Match, MatchList
from tcadmin.util.scopes import normalizeScopes

from ..util.matching import (
    GroupGrantee,
    ProjectGrantee,
    RoleGrantee,
    branch_match,
    glob_match,
    project_match,
)
from .ciconfig.environment import Environment
from .ciconfig.grants import Grant
from .ciconfig.projects import Project

LEVEL_PRIORITIES = {1: "low", 2: "low", 3: "highest"}

# Manage only the role namespaces that grants own; `active_scm_level_*` roles are
# managed by scm_group_roles and hook-id roles by hooks/in_tree_actions/etc.
managed = MatchList(
    [
        Match(
            "Role=.*",
            excludes=[
                "Role=hook-id:.*",  # managed by hooks / in_tree_actions
                "Role=mozilla-group:active_scm_level_[123]",  # managed by scm_group_roles
                "Role=project:fuzzing/.*",  # managed externally
            ],
        ),
        r"Role=hook-id:project\-fuzzing/\*",
        # The project-bugbug hooks are deployed by mozilla/ai-dev releases, but
        # their roles are defined in grants.d/bugbug.yml.
        r"Role=hook-id:project\-bugbug/.*",
    ]
)


def job_to_role_suffix(job, pr_policy):
    # Normalize any `pull-request:` jobs to their appropriate role
    # suffix.
    if job == "pull-request:untrusted" and pr_policy == "public_restricted":
        return "pull-request-untrusted"
    elif job.startswith("pull-request"):
        return "pull-request"
    return job


def format_role_id(project, job, pr_policy):
    suffix = job_to_role_suffix(job, pr_policy)
    if project.role_prefix.endswith("*"):
        return project.role_prefix
    else:
        return f"{project.role_prefix}:{suffix}"


class _ScopeFormatter(string.Formatter):
    """A formatter that substitutes fixed values for selected fields."""

    def __init__(self, overrides):
        self.overrides = overrides

    def get_field(self, field_name, args, kwargs):
        if field_name in self.overrides:
            return self.overrides[field_name], field_name
        return super().get_field(field_name, args, kwargs)


def format_scope(project, scope, level, priority):
    """Return the list of scopes resulting from substituting ``project``'s
    values into ``scope``.

    Any field resolving to a list produces one scope per item, e.g.
    ``{features[foo][bar]}`` where the project has ``foo: {bar: [a, b]}``.
    Multiple list fields produce their cartesian product.
    """
    # perform substitutions as grant file describes
    subs = {}
    subs["alias"] = project.alias
    if level:
        subs["level"] = level
    if priority:
        subs["priority"] = priority
    if project.trust_domain:
        subs["trust_domain"] = project.trust_domain
    if project.trust_project:
        subs["trust_project"] = project.trust_project
    if project.lando_repo:
        subs["lando_repo"] = project.lando_repo
    subs["features"] = project.features

    try:
        subs["repo_path"] = project.repo_path
    except AttributeError:
        pass  # not an known supported repo..

    formatter = string.Formatter()
    list_fields = {}
    for _, field_name, _, _ in formatter.parse(scope):
        if field_name is None or field_name in list_fields:
            continue
        value, _ = formatter.get_field(field_name, (), subs)
        if isinstance(value, list):
            list_fields[field_name] = value

    if not list_fields:
        return [scope.format(**subs)]

    names = list(list_fields)
    return [
        _ScopeFormatter(dict(zip(names, values))).format(scope, **subs)
        for values in itertools.product(*list_fields.values())
    ]


def add_scopes_for_projects(grant, grantee, add_scope, projects):
    for project in projects:
        if not project_match(grantee, project):
            continue

        branch_jobs = set()
        non_branch_jobs = set()
        for job in grantee.job:
            if job == "*":
                branch_jobs.add("branch:*")
                non_branch_jobs.add(job)
            elif job.startswith("branch"):
                branch_jobs.add(job)
            else:
                non_branch_jobs.add(job)

        # Force being explicit with pull-request policies. Otherwise, the `pull-request`
        # job would be equivalent to `pull-request:trusted`, which may not be intended.
        if "pull-request" in non_branch_jobs:
            raise RuntimeError(
                "Invalid job 'pull-request'! Use 'pull-request:*' instead."
            )

        pr_policy = (project.feature("github-pull-request", key="policy") or "").strip()

        if "*" in non_branch_jobs and project.repo_type == "git":
            # Github mixes pull-requests and other tasks under the same role
            # prefix, so a bare `*` job role also applies to pull-requests via
            # Taskcluster's wildcard role matching (eg. `assume:repo:.../pull-request`
            # resolves against a `repo:.../*` role). Always split `*` into the
            # individual jobs so pull-request roles are only ever created -- and
            # scoped -- when the project explicitly opts in via a
            # `github-pull-request` policy below. Otherwise a repo that enables
            # pull-requests in its own `.taskcluster.yml` but declares no
            # `github-pull-request` feature here would silently grant its full
            # branch-push scope set to (even untrusted) pull requests.
            non_branch_jobs.remove("*")
            non_branch_jobs.update(
                {
                    "pull-request:*",
                    "cron:*",
                    "action:*",
                    "pr-action:*",
                    "release:*",
                }
            )

        # Only grant scopes to `cron:` or `action:` jobs if the corresponding features
        # are enabled. This allows having generic grants that don't generate unused
        # roles
        if not project.feature("taskgraph-cron"):
            non_branch_jobs = {
                job for job in non_branch_jobs if not job.startswith("cron:")
            }
        if not project.feature("taskgraph-actions") and not project.feature(
            "gecko-actions"
        ):
            non_branch_jobs = {
                job for job in non_branch_jobs if not job.startswith("action:")
            }
        if not project.feature("pr-actions"):
            non_branch_jobs = {
                job for job in non_branch_jobs if not job.startswith("pr-action:")
            }

        # Only grant pull-request scopes where it makes sense.
        if (
            project.repo_type != "git"
            or not pr_policy
            or not grantee.include_pull_requests
            or (grantee.level and 1 not in grantee.level)
        ):
            non_branch_jobs = {
                job
                for job in non_branch_jobs
                if not job.startswith("pull-request")
                and not job.startswith("pr-action")
            }

        if "pull-request:*" in non_branch_jobs:
            non_branch_jobs.remove("pull-request:*")
            non_branch_jobs.update({"pull-request:trusted", "pull-request:untrusted"})

        # Remove any 'pull-request:trusted' jobs for projects using the 'public' policy.
        # Similarly, remove any 'pull-request:untrusted' jobs for projects using the
        # 'collaborators' policy. Only the 'public_restricted' policy supports both at
        # the same time.
        if pr_policy == "public":
            non_branch_jobs.discard("pull-request:trusted")
        elif pr_policy.startswith("collaborators"):
            non_branch_jobs.discard("pull-request:untrusted")

        # A wildcard role_prefix (eg. `repo:github.com/mozilla/*`) is one role
        # that also matches the project's pull-request roles, so only grant to
        # it if the grant reaches every pull request the policy allows.
        if project.role_prefix.endswith("*") and pr_policy:
            pr_jobs = {"pull-request:trusted", "pull-request:untrusted"}
            if pr_policy == "public":
                pr_jobs = {"pull-request:untrusted"}
            elif pr_policy.startswith("collaborators"):
                pr_jobs = {"pull-request:trusted"}
            if not pr_jobs <= non_branch_jobs:
                continue

        # sort the jobs so that roles are always generated in the same order,
        # regardless of the iteration order of the sets above
        for job in sorted(non_branch_jobs):
            roleId = format_role_id(project, job, pr_policy)
            level = project.level

            # If the grantee has a level, use the project's level to filter out
            # actions and cron. Pull requests are hardcoded to L1 and were already
            # filtered out above.
            if (
                project.repo_type == "git"
                and not job.startswith("pull-request")
                and (grantee.level and level not in grantee.level)
            ):
                continue

            # This is explicitly fetched before we override level for pull
            # requests due to us granting them `highest` priority in the past.
            # Ideally we'd stop doing this, but it requires all GitHub repositories
            # to start using a different priority for their PR tasks before
            # we can do so.
            priority = LEVEL_PRIORITIES[level]
            # In order to avoid granting pull-requests graphs
            # access to the level-3 workers, we overwrite their value here
            if job.startswith("pull-request") or job.startswith("pr-action"):
                level = 1

            for scope in grant.scopes:
                for formatted in format_scope(project, scope, level, priority):
                    add_scope(roleId, formatted)

        for branch in project.branches:
            if not branch_match(grantee, project, branch):
                continue

            for job in sorted(branch_jobs):
                # skip jobs that don't match the current branch. this avoids cases
                # where we have things like:
                # grantee.jobs = ["branch:main", "branch:other"]
                # ...and "branch:other" jobs get added while we're in the "main"
                # branch loop
                if not glob_match([job.split(":")[1]], branch.name):
                    continue

                # skip branches that don't match the grantee's level, if specified.
                if grantee.level and branch.level not in grantee.level:
                    continue

                # We always use the branch name from the `project` even if the job is
                # `branch:*`. This is to ensure that we don't grant things to all
                # branches in a block that is also conditional on level. All branches
                # can _still_ be granted things, but only if there is a branch named `*`
                # in the project configuration.
                roleId = format_role_id(project, f"branch:{branch.name}", "")
                priority = LEVEL_PRIORITIES[branch.level]

                for scope in grant.scopes:
                    for formatted in format_scope(
                        project, scope, branch.level, priority
                    ):
                        add_scope(roleId, formatted)


def add_scopes_for_groups(grant, grantee, add_scope):
    for group in grantee.groups:
        roleId = f"project:releng:ci-group:{group}"
        for scope in grant.scopes:
            # use an empty format() to catch any stray {..} in the scope
            add_scope(roleId, scope.format())


def add_scopes_for_roles(grant, grantee, add_scope):
    for role in grantee.roles:
        for scope in grant.scopes:
            # use an empty format() to catch any stray {..} in the scope
            add_scope(role, scope.format())


def apply_grant(grant, projects, environment, add_scope):
    """Call `add_scope(roleId, scope)` for each scope that `grant` gives."""
    if grant.environments and environment.name not in grant.environments:
        return
    for grantee in grant.grantees:
        if isinstance(grantee, ProjectGrantee):
            add_scopes_for_projects(grant, grantee, add_scope, projects)
        elif isinstance(grantee, GroupGrantee):
            add_scopes_for_groups(grant, grantee, add_scope)
        elif isinstance(grantee, RoleGrantee):
            add_scopes_for_roles(grant, grantee, add_scope)
        else:
            raise RuntimeError("unknown grantee!")


async def update_resources(resources):
    """
    Manage the scopes granted to projects.  This file interprets `grants.d` yml files
    in fxci-config. Its behavior is largely documented in the comment in that file.
    """

    grants = await Grant.fetch_all()
    projects = await Project.fetch_all()
    environment = await Environment.current()

    # calculate scopes..
    roles = {}

    def add_scope(roleId, scope):
        roles.setdefault(roleId, []).append(scope)

    for grant in grants:
        apply_grant(grant, projects, environment, add_scope)

    # ..and add the roles
    for roleId, scopes in roles.items():
        role = Role(
            roleId=roleId,
            scopes=normalizeScopes(scopes),
            description="Scopes in this role are defined in "
            "[fxci-config/grants.d]"
            "(https://github.com/mozilla-releng/fxci-config/blob/main/grants.d).",
        )
        resources.add(role)
