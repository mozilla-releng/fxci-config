# fxci-config

## YAML files

Each YAML file in the repo root begins with a comment describing its purpose and schema.
Read that comment before adding or modifying entries. Key files:

- `clients.yml` — static Taskcluster clients (see header)
- `clients-interpreted.yml` — templated clients expanded per trust domain (see header)
- `grants.d/grants.yml` — shared grant definitions (see header for format); per-trust-domain grants live in
  `grants.d/<trust-domain>.yml`
- `projects.yml` — project/repository definitions (see header)
- `worker-pools.yml` — worker pool definitions (see header)
- `environments.yml` — `firefoxci` (production) and `staging` environment configs

## Workflow

1. Make changes in a local clone.
2. Determine which environment applies (options in `environments.yml`; usually `firefoxci`).
3. Run `tc-admin diff --environment=firefoxci` and `tc-admin check --environment=firefoxci`.
4. Submit for review — changes auto-apply to `firefoxci` (production) on landing.

For staging: comment `/taskcluster apply-staging` on the PR to apply, or run
`tc-admin apply --environment=staging` locally. Validate against staging first when
touching scopes, worker configs, or fxci-config itself.

## Verification

Before committing, run `tc-admin diff` to preview the Taskcluster resources that would
change. You need Taskcluster credentials with the `auth:list-clients` and
`auth:audit-history:hook` scopes, and a GitHub token to avoid rate limits (see
`README.md` "Initial Setup" for `GITHUB_TOKEN`).

```bash
TASKCLUSTER_ROOT_URL=https://firefox-ci-tc.services.mozilla.com \
  taskcluster signin --scope auth:list-clients --scope auth:audit-history:hook > $TMPDIR/tc-creds.sh
source $TMPDIR/tc-creds.sh
GITHUB_TOKEN=$(gh auth token) uv run tc-admin diff --environment firefoxci
```

## Common review pitfalls

These come up again and again in review. `tc-admin check` enforces the ones
naming a check; the rest need judgement.

### Scopes and grants

- Grant the narrowest scope that works. Avoid wildcards like `notify:email:*`,
  `queue:route:notify.*` or `queue:create-task:*:<trust-domain>-*`: name the
  address, route or pool, and keep the level in pool and scheduler ids.
- A `project:` grantee without `job:` reaches every job, pull requests included.
  Pull requests anyone can open (untrusted ones, or all of them under the
  `public` policy) must not get secrets, private artifacts or elevated workers
  (`check_untrusted_pull_requests_get_no_sensitive_scopes`).
- Level 1 contexts (try, pull requests, level 1 branches) must not reach level 3
  pools (`check_level_1_cannot_create_level_3_tasks` covers `<trust-domain>-3/*`),
  release signing or level 3 secrets.
- Before adding a grant, look for the scope in `grants.d/` and in the generated
  role. Don't repeat what a feature like `trust-domain-scopes` already gives
  (`check_no_grants_redundant_with_features`); if a block with the same scopes
  exists, add the grantee to its `to:`. Two blocks may share a scope when each
  needs it for its own reason.
- Put grants for one trust domain in `grants.d/<trust-domain>.yml`, not
  `grants.d/grants.yml`.
- Prefer granting to groups over individual `login-identity:` roles.
- When granting to `branch:*`, consider whether `action:*`, `cron:*` and
  `pr-action:*` need it too. When removing a client, hook or pool, remove the
  grants only it used.
- Some scopes come in pairs: `hooks:get-trigger-token` with
  `hooks:reset-trigger-token`, and signing worker types with their
  `releng:signing:cert:` scopes.

### Hooks

- Scopes a hook template uses must be in the hook's `scopes` in `hooks.yml`
  (`check_hook_task_scopes_are_granted`).
- Update `trigger_schema` when the payload changes, and check the rendered hook
  with `tc-admin diff --grep <hook-id>`.
- Don't rename hook ids, project aliases or index routes without checking who
  uses them.

### Worker pools

- In new pool ids, put `{suffix}` last (gecko taskgraph expects it there) and
  leave machine types out of the name.
- Only use regions with hg clonebundles for pools whose tasks clone from hg.
- Say why `maxCapacity`, machine type or disk changes are needed, linking the
  bug or data behind them. Check `git log -S` before raising a capacity someone
  lowered on purpose.

### The pull request

- One change per pull request; no unrelated edits.
- Link a bug or explain why in the commit message. Keep the title and
  description short and make sure they match the diff.
- Keep comments short and accurate, and put history in the commit message.
  Don't state platform behaviour you haven't checked.
- Read the `tc-admin diff` before asking for review and explain anything
  unexpected, especially deletions. A refactor should produce no diff.
- Don't add helpers, cleanup code or tests nobody asked for.
