# This Source Code Form is subject to the terms of the Mozilla Public License,
# v. 2.0. If a copy of the MPL was not distributed with this file, You can
# obtain one at http://mozilla.org/MPL/2.0/.
import re
from collections import Counter, defaultdict
from urllib.parse import urlparse

import attr
import pytest
import regex
from taskcluster.utils import scopeMatch

from ciadmin.generate.ciconfig.environment import Environment
from ciadmin.generate.ciconfig.grants import Grant
from ciadmin.generate.ciconfig.projects import Project
from ciadmin.generate.grants import apply_grant
from ciadmin.generate.worker_pools import managed
from ciadmin.util.matching import ProjectGrantee

RUN_AS_ADMINISTRATOR_PREFIX = "generic-worker:run-as-administrator:"
OS_GROUP_PREFIX = "generic-worker:os-group:"
# Linux os-groups that give tasks root(-equivalent) access, and so can make
# persistent changes. Ubuntu grants sudo to both `sudo` and the legacy `admin`.
SUDO_OS_GROUPS = ("admin", "docker", "snap_sudo", "sudo")
# (pool, os-group) pairs allowed despite running more than one task.
SUDO_OS_GROUP_EXCEPTIONS = {
    # Pre-existing; only trusted generic-worker CI tasks are granted this.
    ("proj-taskcluster/gw-ubuntu-24-04-gui", "docker"),
}


def _is_windows_worker_pool(worker_pool_id):
    return "win" in worker_pool_id.split("/", 1)[-1].lower()


def _runs_one_task(worker_pool):
    launch_configs = worker_pool.config.get("launchConfigs", [])
    return bool(launch_configs) and all(
        launch_config.get("workerConfig", {})
        .get("genericWorker", {})
        .get("config", {})
        .get("numberOfTasksToRun")
        == 1
        for launch_config in launch_configs
    )


def _level_regex(projects, level):
    prefixes = {"level", "in-tree-action"} | {p.trust_domain for p in projects}
    return re.compile(f"({'|'.join(sorted(prefixes))})[-_]{level}")


def _level_1_matcher(projects):
    """Return a predicate telling whether a role id is a level 1 context."""
    level_1 = _level_regex(projects, 1)
    pr = re.compile(r":pull-request(-untrusted)?$")

    def is_level_1(role):
        if role.startswith("repo:"):
            # Check whether the associated project is level 1.
            repo_url = role.split(":")[1]
            for project in projects:
                result = urlparse(project.repo)
                if repo_url != result.netloc + result.path:
                    continue

                if project.access == "scm_level_1":
                    return True

                if ":branch:" in role:
                    branch = role.split(":")[-1]
                    if project.get_branch(branch).level == 1:
                        return True

            # Check whether the role corresponds to a pull request.
            if pr.search(role):
                return True

        # Fallback to whether the level-1 regex matches.
        return bool(level_1.search(role))

    return is_level_1


@pytest.mark.asyncio
async def check_grant_aliases():
    """
    Ensures that we don't grant things to non-existent projects.
    """
    grants = await Grant.fetch_all()
    aliases = {p.alias for p in await Project.fetch_all()}
    unknown_aliases = set()

    for grant in grants:
        for grantee in grant.grantees:
            if not isinstance(grantee, ProjectGrantee):
                continue
            if not grantee.alias:
                continue

            if isinstance(grantee.alias, str):
                grantee_aliases = {grantee.alias}
            else:
                grantee_aliases = set(grantee.alias)

            unknown_aliases.update(grantee_aliases - aliases)

    if unknown_aliases:
        print(
            "Grants are given to the following undefined projects:\n"
            + "\n".join(sorted(unknown_aliases))
        )
    assert not unknown_aliases


@pytest.mark.asyncio
async def check_grant_pools(generate_resources):
    """
    Ensures that we don't grant things for non-existent worker pools.
    """
    generated = await generate_resources("worker_pools")

    # Known scopes that reference worker-pools.
    prefixes = (
        "generic-worker:allow-rdp:",
        "generic-worker:os-group:",
        "generic-worker:run-as-administrator:",
        "queue:create-task:",
        "queue:quarantine-worker:",
    )
    # These providers are not managed by worker-manager, so valid pools can't
    # be detected.
    ignore_providers = {
        "bitbar",
        "built-in",
        "lambda",
        "performance-hardware",
        "proj-autophone",
        "releng-hardware",
        "scriptworker-k8s",
        "scriptworker-prov-v1",
        "test-provisioner",
    }

    # We validate the raw grants rather than the generated grants to allow for
    # things like `{trust_domain}-t/*`. This will inevitably generate scopes
    # that don't reference valid pools, but that's ok as the intent of this
    # check is to keep grants.d yml files clean, not the generated grants.
    grants = await Grant.fetch_all()
    pools = [p.workerPoolId for p in generated.filter("WorkerPool=.*")]
    invalid_scopes = set()

    for grant in grants:
        for scope in grant.scopes:
            assert isinstance(scope, str)

            if not scope.startswith(prefixes):
                continue

            target_pool = scope.rsplit(":", 1)[-1]

            # These scopes can have slashes *after* the worker-pool.
            if "os-group" in scope or "quarantine-worker" in scope:
                parts = target_pool.split("/")[:2]
                target_pool = "/".join(parts)

            # Scope uses interpolation (see note above) or a parameterized-role
            # placeholder (`<..>`), neither of which references a concrete pool.
            if (
                "{trust_domain}" in target_pool
                or "{level}" in target_pool
                or "<..>" in target_pool
            ):
                continue

            # Scope uses a wildcard which encompasses providers outside of
            # worker-manager's control.
            if "/" not in target_pool:
                continue

            # Scope uses a provider not managed by worker-manager.
            provider = target_pool.split("/")[0]
            if provider in ignore_providers:
                continue

            # The scope must be able to refer to some pool: one we generate, or
            # one we don't manage (such as those fuzzing-decision creates in
            # proj-fuzzing). We can't know which unmanaged pools exist, so
            # mistakes in scopes that can refer to them aren't caught here.
            resource = f"WorkerPool={target_pool.removesuffix('*')}"
            if target_pool.endswith("*"):
                prefix = target_pool.removesuffix("*")
                generated = any(pool.startswith(prefix) for pool in pools)
                # Could some pool ID starting with this prefix be unmanaged:
                # carved out by an exclude, or matched by no include?
                unmanaged = any(
                    regex.fullmatch(exclude, resource, partial=True)
                    for entry in managed
                    for exclude in entry.excludes
                ) or not any(
                    regex.fullmatch(entry.include, resource, partial=True)
                    for entry in managed
                )
            else:
                generated = target_pool in pools
                unmanaged = not managed.matches(resource)
            if not (generated or unmanaged):
                invalid_scopes.add(scope)

    if invalid_scopes:
        print(
            "Grants are given for the following undefined worker-pools:\n"
            + "\n".join(sorted(invalid_scopes))
        )
    assert not invalid_scopes


@pytest.mark.asyncio
async def check_run_as_administrator_pools_run_one_task(generate_resources):
    """Ensure administrator tasks cannot persist changes for subsequent tasks."""
    generated = await generate_resources("grants", "worker_pools")
    windows_pools = {
        pool.workerPoolId: pool
        for pool in generated.filter("WorkerPool=.*")
        if _is_windows_worker_pool(pool.workerPoolId)
        and not pool.workerPoolId.startswith("proj-fuzzing/")
    }
    administrator_scopes = {
        scope
        for role in generated.filter("Role=.*")
        for scope in role.scopes
        if scope.startswith(RUN_AS_ADMINISTRATOR_PREFIX)
        and not scope.startswith(f"{RUN_AS_ADMINISTRATOR_PREFIX}proj-fuzzing/")
        and not scope.startswith(f"{RUN_AS_ADMINISTRATOR_PREFIX}test-provisioner/")
    }

    ineligible_pools = defaultdict(set)
    for scope in administrator_scopes:
        matches = {
            pool_id
            for pool_id in windows_pools
            if scopeMatch([scope], [[f"{RUN_AS_ADMINISTRATOR_PREFIX}{pool_id}"]])
        }
        if not matches:
            ineligible_pools[scope].add("<no configured matching pool>")
            continue

        ineligible_pools[scope].update(
            pool_id for pool_id in matches if not _runs_one_task(windows_pools[pool_id])
        )

    ineligible_pools = {
        scope: pools for scope, pools in ineligible_pools.items() if pools
    }
    if ineligible_pools:
        print(
            "Administrator scopes may only target Windows pools configured to run "
            "one task:"
        )
        for scope, pools in sorted(ineligible_pools.items()):
            print(f"{scope}: {', '.join(sorted(pools))}")
    assert not ineligible_pools


@pytest.mark.asyncio
async def check_sudo_os_group_pools_run_one_task(generate_resources):
    """Ensure tasks granted sudo cannot persist changes for subsequent tasks."""
    generated = await generate_resources("grants", "worker_pools")
    os_group_scopes = [
        scope
        for role in generated.filter("Role=.*")
        for scope in role.scopes
        if scope.startswith(OS_GROUP_PREFIX)
    ]

    ineligible_pools = defaultdict(set)
    for pool in generated.filter("WorkerPool=.*"):
        # proj-fuzzing grants itself every os-group on its own pools.
        if pool.workerPoolId.startswith("proj-fuzzing/"):
            continue
        for group in SUDO_OS_GROUPS:
            if (pool.workerPoolId, group) in SUDO_OS_GROUP_EXCEPTIONS:
                continue
            scope = f"{OS_GROUP_PREFIX}{pool.workerPoolId}/{group}"
            if scopeMatch(os_group_scopes, [[scope]]) and not _runs_one_task(pool):
                ineligible_pools[group].add(pool.workerPoolId)

    if ineligible_pools:
        print("Pools granting sudo os-groups must be configured to run one task:")
        for group, pools in sorted(ineligible_pools.items()):
            print(f"{group}: {', '.join(sorted(pools))}")
    assert not ineligible_pools


@pytest.mark.asyncio
async def check_insecure_grants(generate_resources):
    """
    Ensures we don't grant any level 3 scopes to level 1 contexts.
    """
    roles = (await generate_resources()).filter("Role=.*")
    projects = await Project.fetch_all()

    level_3 = _level_regex(projects, 3)
    is_level_1 = _level_1_matcher(projects)

    insecure_scopes = defaultdict(set)
    for role in roles:
        if not is_level_1(role.roleId):
            continue

        level_3_scopes = {s for s in role.scopes if level_3.search(s)}
        if level_3_scopes:
            insecure_scopes[role.roleId].update(level_3_scopes)

    if insecure_scopes:
        print("Level 3 scopes are granted to level 1 contexts:")
        for roleId, scopes in insecure_scopes.items():
            print(f"{roleId} is granted the follow scopes that are considered level 3:")
            print(sorted(scopes))
            print()
    assert not insecure_scopes


@pytest.mark.asyncio
async def check_no_pull_request_index_writes(generated):
    """Ensures that pull-request roles can't write to an index namespace that
    isn't confined to pull-requests."""
    roles = generated.filter("Role=.*")
    pr = re.compile(r":pull-request(-untrusted)?$")
    index_write_scope = re.compile(r"^(?:index:insert-task:|queue:route:index\.)(.+)$")
    safe_namespace = re.compile(
        r"(?:^|[.-])(?:pr|head|level-1|garbage|staging)(?:[.-]|$)"
    )

    insecure_scopes = defaultdict(set)
    for role in roles:
        if not pr.search(role.roleId):
            continue

        for scope in role.scopes:
            match = index_write_scope.match(scope)
            if not match:
                continue
            if safe_namespace.search(match.group(1)):
                continue
            insecure_scopes[role.roleId].add(scope)

    if insecure_scopes:
        print(
            "Pull-request roles are granted write access to non pull-request indexes:"
        )
        for roleId, scopes in sorted(insecure_scopes.items()):
            print(f"{roleId} is granted the following index scopes:")
            print(sorted(scopes))
            print()
    assert not insecure_scopes


@pytest.mark.asyncio
async def check_pull_request_roles_require_feature(generated):
    """Ensures no scopes can reach pull requests for a git project that hasn't
    opted into them via the `github-pull-request` feature.

    taskcluster-github assigns a pull-request task `assume:repo:<..>:pull-request`
    based on the repo's own `.taskcluster.yml`, regardless of what fxci-config
    believes. So a project without the feature must have neither a
    `:pull-request` / `:pull-request-untrusted` role, nor a bare `:*` role that
    wildcard-matches one -- either would silently grant the project's branch-push
    scopes to (even untrusted) pull requests. See bug 2070519.
    """
    roles = {role.roleId: role for role in generated.filter("Role=.*")}
    projects = await Project.fetch_all()

    offending = defaultdict(set)
    for project in projects:
        # Only GitHub repos have pull requests.
        if project.repo_type != "git":
            continue
        if project.feature("github-pull-request"):
            continue

        prefix = project.role_prefix
        if prefix.endswith("*"):
            # A wildcard prefix (eg. `repo:github.com/org/*`) is emitted as a
            # single role that covers every job -- pull-requests included -- so
            # that one role is the only thing that could leak. Appending a
            # `:pull-request` suffix here would name a role that never exists.
            forbidden = (prefix,)
        else:
            # A non-wildcard repo must have neither a bare `:*` role (which
            # wildcard-matches `assume:repo:<..>:pull-request`) nor an explicit
            # pull-request role.
            forbidden = (
                f"{prefix}:*",
                f"{prefix}:pull-request",
                f"{prefix}:pull-request-untrusted",
            )
        for roleId in forbidden:
            role = roles.get(roleId)
            if role and role.scopes:
                offending[project.alias].add(roleId)

    if offending:
        print(
            "These projects lack a `github-pull-request` feature but have roles "
            "that would grant scopes to pull requests:"
        )
        for alias, roleIds in sorted(offending.items()):
            print(f"{alias}: {', '.join(sorted(roleIds))}")
    assert not offending


@pytest.mark.asyncio
async def check_inaccessible_pools(generated):
    """
    Checks for pools that no roles (other than root) are able to create tasks in.
    """
    roles = generated.filter("Role=.*")
    # Ignore 'root' level roles.
    ignore_roles = {
        "mozilla-group:fxci_tc_admins",
        "mozilla-group:releng",
        "mozilla-group:team_relops",
        "mozilla-group:team_taskcluster",
    }
    roles = [role for role in roles if all(i not in role.roleId for i in ignore_roles)]

    pools = [
        p.workerPoolId
        for p in generated.filter("WorkerPool=.*")
        if not p.workerPoolId.endswith("-alpha")
    ]
    remaining_pools = set(pools)

    priorities = {
        "highest",
        "very-high",
        "high",
        "medium",
        "low",
        "very-low",
        "lowest",
        "normal",
    }
    for pool in pools:
        required_scopes = []
        for priority in priorities:
            required_scopes.append([f"queue:create-task:{priority}:{pool}"])

        for role in roles:
            if scopeMatch(role.scopes, required_scopes):
                remaining_pools.remove(pool)
                break

    if remaining_pools:
        print(
            "No roles have scopes to use the following pools:\n  "
            + "\n  ".join(sorted(remaining_pools))
        )
    assert not remaining_pools


@pytest.mark.asyncio
async def check_no_grants_redundant_with_features():
    """
    Ensures grants don't repeat scopes that project features already give.

    Flags a scope listed twice in one grant entry, a scope line whose scopes
    a feature already gives to every role it reaches, and a non-feature
    grantee whose scopes are all given by features. Overlap between two
    features is fine: each feature must work on its own.
    """
    grants = await Grant.fetch_all()
    projects = await Project.fetch_all()
    environment = await Environment.current()

    def is_feature(grantee):
        return (
            isinstance(grantee, ProjectGrantee)
            and grantee.feature
            and not grantee.alias
        )

    def given(grant):
        result = set()
        apply_grant(grant, projects, environment, lambda *rs: result.add(rs))
        return result

    from_features = set()
    for grant in grants:
        features = [g for g in grant.grantees if is_feature(g)]
        # A feature grant limited to some environments doesn't make a grant
        # redundant: the other environments still need it.
        if features and not grant.environments:
            from_features |= given(attr.evolve(grant, grantees=features))

    redundant = set()
    for grant in grants:
        entry = f"grant starting `{grant.scopes[0]}`"
        for scope, count in Counter(grant.scopes).items():
            if count > 1:
                redundant.add(f"{entry}: `{scope}` is listed {count} times")
        if not any(is_feature(g) for g in grant.grantees):
            for scope in grant.scopes:
                scopes = given(attr.evolve(grant, scopes=[scope]))
                if scopes and scopes <= from_features:
                    redundant.add(f"{entry}: `{scope}` is given by a feature")
        for grantee in grant.grantees:
            if is_feature(grantee):
                continue
            scopes = given(attr.evolve(grant, grantees=[grantee]))
            if scopes and scopes <= from_features:
                redundant.add(f"{entry}: grantee {grantee} gets it all from features")

    if redundant:
        print("Remove these grants; the roles already have the scopes:")
        print("\n".join(sorted(redundant)))
    assert not redundant


# Scope prefixes that pull requests from untrusted contributors must not get.
UNTRUSTED_PR_DENIED_PREFIXES = (
    "auth:aws-s3:",
    "auth:gcp:",
    "docker-worker:capability:privileged",
    "generic-worker:os-group:",
    "generic-worker:run-as-administrator:",
    "queue:get-artifact:private/",
    "secrets:get:",
)
UNTRUSTED_PR_ALLOWED = {
    # Marked public in grants.yml.
    "secrets:get:project/taskcluster/gecko/hgfingerprint",
    "secrets:get:project/taskcluster/gecko/hgmointernal",
}


def _is_denied_for_untrusted_prs(scope):
    if scope in UNTRUSTED_PR_ALLOWED:
        return False
    if scope.startswith(UNTRUSTED_PR_DENIED_PREFIXES):
        return True
    # A wildcard like `secrets:*` covers the denied prefixes too.
    return scope.endswith("*") and any(
        prefix.startswith(scope[:-1]) for prefix in UNTRUSTED_PR_DENIED_PREFIXES
    )


@pytest.mark.asyncio
async def check_untrusted_pull_requests_get_no_sensitive_scopes(
    generated, generated_resolver
):
    """
    Ensures the roles that anyone who can open a pull request reaches get no
    secrets, private artifacts or elevated workers: `:pull-request-untrusted`
    roles, the `:pull-request` role of projects with the `public` policy, and
    the pull requests of org-wide projects' repos.
    A grant without `job:` reaches these roles too.
    """
    projects = await Project.fetch_all()
    untrusted = {
        role.roleId
        for role in generated.filter("Role=.*")
        if role.roleId.endswith(":pull-request-untrusted")
    }
    for project in projects:
        policy = (project.feature("github-pull-request", key="policy") or "").strip()
        if policy not in ("public", "public_restricted"):
            continue
        suffix = "pull-request" if policy == "public" else "pull-request-untrusted"
        if project.role_prefix.endswith("*"):
            # An org-wide project also covers repos with no project of their own.
            untrusted.add(f"{project.role_prefix[:-1]}any-repo:{suffix}")
        elif policy == "public":
            untrusted.add(f"{project.role_prefix}:{suffix}")

    insecure = defaultdict(set)
    for roleId in untrusted:
        for scope in generated_resolver.expandScopes([f"assume:{roleId}"]):
            if _is_denied_for_untrusted_prs(scope):
                insecure[roleId].add(scope)

    if insecure:
        print("Untrusted pull requests are granted sensitive scopes:")
        for roleId, scopes in sorted(insecure.items()):
            print(f"{roleId}: {', '.join(sorted(scopes))}")
    assert not insecure


@pytest.mark.asyncio
async def check_level_1_cannot_create_level_3_tasks(
    generated, generated_resolver, queue_priorities
):
    """
    Ensures no level 1 context can create tasks in a `<trust-domain>-3/*`
    worker pool, including through wildcards like `queue:create-task:*:gecko-*`
    that `check_insecure_grants` doesn't match.
    """
    projects = await Project.fetch_all()
    is_level_1 = _level_1_matcher(projects)
    trust_domains = "|".join(sorted({p.trust_domain for p in projects}))
    level_3_pool = re.compile(f"^({trust_domains})-3/")
    targets = [
        f"queue:create-task:{priority}:{pool.workerPoolId}"
        for pool in generated.filter("WorkerPool=.*")
        if level_3_pool.match(pool.workerPoolId)
        for priority in queue_priorities
    ]

    insecure = defaultdict(set)
    for role in generated.filter("Role=.*"):
        if not is_level_1(role.roleId):
            continue
        # A task never holds `assume:` of a wildcard role; that would expand
        # to every role it matches.
        if role.roleId.endswith("*"):
            scopes = generated_resolver.expandScopes(list(role.scopes))
        else:
            scopes = generated_resolver.expandScopes([f"assume:{role.roleId}"])
        for scope in scopes:
            if not scope.startswith("queue:create-task:"):
                continue
            if any(scopeMatch([scope], [[target]]) for target in targets):
                insecure[role.roleId].add(scope)

    if insecure:
        print("Level 1 contexts can create tasks in level 3 pools:")
        for roleId, scopes in sorted(insecure.items()):
            print(f"{roleId}: {', '.join(sorted(scopes))}")
    assert not insecure
