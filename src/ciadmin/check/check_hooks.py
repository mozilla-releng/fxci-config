# This Source Code Form is subject to the terms of the Mozilla Public License,
# v. 2.0. If a copy of the MPL was not distributed with this file, You can
# obtain one at http://mozilla.org/MPL/2.0/.

from tcadmin.util.scopes import satisfies


def _static_task_scopes(task):
    """Return the task's scopes that don't depend on the trigger payload."""
    scopes = []
    for part in task.get("$merge", [task]):
        if isinstance(part, dict) and isinstance(part.get("scopes"), (list, tuple)):
            scopes += [s for s in part["scopes"] if isinstance(s, str) and "$" not in s]
    return scopes


def check_hook_task_scopes_are_granted(generated, generated_resolver):
    """
    Ensures each hook's role grants the scopes its task asks for, otherwise
    the task can't be created when the hook fires. Scopes added to a hook
    template must also be listed in that hook's `scopes` in hooks.yml.
    Scopes that JSON-e renders when the hook fires aren't checked, nor are
    templates wrapped in JSON-e operators other than `$merge`.
    """
    missing = {}
    for hook in generated.filter("Hook=.*"):
        hook_id = f"{hook.hookGroupId}/{hook.hookId}"
        static = _static_task_scopes(hook.task)
        # Taskcluster gives every request the anonymous role too.
        granted = generated_resolver.expandScopes(
            [f"assume:hook-id:{hook_id}", "assume:anonymous"]
        )
        if not_granted := [s for s in static if not satisfies(granted, [s])]:
            missing[hook_id] = not_granted

    if missing:
        print("These hooks' tasks ask for scopes their hook role doesn't grant:")
        for hook_id, scopes in sorted(missing.items()):
            print(f"{hook_id}: {', '.join(scopes)}")
    assert not missing
