# Git flow: rulesets and checks

Branches: `main` (releases), `develop` (development), `feature/*`, `release/*`, `hotfix/*`.
Plus two technical exceptions: `claude/*` (Claude sessions push under this name) and
`dependabot/*`.

## Import

GitHub → repository → Settings → Rules → Rulesets → **New ruleset → Import a ruleset**, each file
on its own:

| File | Effect |
|---|---|
| `01-branch-names.json` | New branches only with an allowed name. Existing branches stay. |
| `02-main.json` | `main`: no deletion, no force push, only by PR, merge commits only, conversations resolved, CI (`lint`, `test`) and `Git flow check` green. |
| `03-develop.json` | The same for `develop`; additionally a PR branch must be up to date with develop, and the checks do not apply when develop is created. Deploy keys may push directly (only for the automatic merge main → develop, see below). |

The repository owner's account is in all three rulesets as a bypass ("Always allow"). **This is
an emergency exit only**: every regular change goes through a PR with green checks. Claude
sessions work with the owner's account, so technically the bypass applies to them too; they never
push directly to main or develop, keep to the branch names and merge into main only after the
owner's explicit yes.

Order: first bring `gitflow.yaml` to `develop` (so that the check `Git flow check` exists), then
import the rulesets.

## Approval

PRs from Claude run under the owner's account, and GitHub does not let anyone approve their own
PR. A required review would therefore block the owner. The number of approvals is 0: the owner's
merge click **is** the approval.

## What rulesets cannot do, and the replacement

| Wish | Ruleset? | Replacement |
|---|---|---|
| Only allowed branch names | yes (restrict creations) | – |
| main/develop only by PR | yes | – |
| Into main only from `release/*`/`hotfix/*` | no | `gitflow.yaml` (required check) |
| Into develop only from `feature/*`, `release/*`, `hotfix/*` | no | `gitflow.yaml` |
| `release/*` branches off develop | no | `gitflow.yaml` checks that the branch has no commits that are only in main |
| `release/*` lands in main **and** develop | no | `sync-develop.yaml`: after every green CI run on main exactly that state is merged into develop (merge commit, no PR). On a conflict nothing is forced: the run fails and opens an issue. |

## Set up the automatic merge main → develop (once)

The push to develop uses a **deploy key**. It can only read and write this repository with git:
no API access, no settings. In the develop ruleset it is the only exception besides the owner;
main has none.

```sh
ssh-keygen -t ed25519 -N '' -C mcp-host-shell-sync-develop -f sync_key
```

1. Settings → Deploy keys → **Add deploy key**: title `sync-develop`, content of `sync_key.pub`,
   tick **Allow write access**.
2. Settings → Secrets and variables → Actions → **New repository secret**: name
   `SYNC_DEPLOY_KEY`, content of `sync_key`. Then delete both files; they are not needed anywhere
   else.
3. When importing `03-develop.json` the deploy-key bypass is already included.

**Limit:** a ruleset exception cannot be restricted to "merge main only". Whoever has the private
key could push arbitrary commits to develop (not to main). That is why it only lives in the
Actions secret, only `sync-develop.yaml` uses it, and `develop-guard.yaml` checks every push to
develop: only merge commits of merged PRs, pure merges of main and pure version commits are
allowed. Anything else turns the run red and opens an issue. Then remove the deploy key and
check develop.

`sync-develop.yaml` and `release.yaml` only run once they are on the default branch (`main`),
because GitHub starts `workflow_run` workflows from there.
