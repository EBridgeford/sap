# opencode worktree strategy for sap

An [opencode](https://opencode.ai) server plugin that creates worktrees with
`git-sap`. Other operations stay plain Git. It is ready to enable and is **not enabled** by this
repository.

## Files

- `index.ts` — the plugin. It registers the strategy with `ctx.worktree.transform` and converts
  strategy failures to `Worktree.OperationError` (with `forceRequired` for dirty removals).
- `strategy.ts` — the strategy. It has no dependencies.
- `strategy.test.ts` — tests against temporary Git repositories under `/tmp/opencode`.
  Tests that need the real binary skip when `../git-sap` is missing. Set `SAP_PLUGIN_TEST_SAP` to use another build.

## Build git-sap

From the repository root:

```sh
blood build --release -o git-sap
```

Put `git-sap` on `PATH` or pass its path as `sapPath` below.

## Enable it

Add the plugin to your opencode configuration (for example `~/.config/opencode/opencode.json`).
Keep the directory setting, which opencode uses for the parent of new worktrees:

```jsonc
{
  "worktree": { "directory": "~/.nosnap/worktrees" },
  "plugins": [
    {
      "package": "/home/eric/projects/sap-linux/opencode-plugin",
      "options": {
        "sapPath": "/home/eric/projects/sap-linux/git-sap",
        "env": {},
        "postCreate": [["scripts/forge", "worktree", "seed"]]
      }
    }
  ]
}
```

Adding the strategy makes it the default for new worktrees. The last active registration wins.
Disable it by adding `"-sap.worktrees"` to the `plugins` array, or remove the entry.
Restart opencode after changing the configuration. Worktrees keep the strategy they were created with, and
removal uses that strategy.

### Options

| Option | Default | Meaning |
| --- | --- | --- |
| `sapPath` | `git-sap` on `PATH`, then `~/projects/sap-linux/git-sap` | Path or command name. A missing or non-executable value falls back to plain Git and logs a warning. |
| `env` | none | Extra variables for git-sap, git and postCreate commands. |
| `postCreate` | none | argv arrays run in the new worktree. A relative path such as `scripts/forge` is skipped when it does not exist there. Other commands run through `PATH`. Failures are logged and do not fail creation. |

Unknown option names and malformed values stop the plugin at load.

## Behaviour

Each operation follows opencode's bundled Git strategy, with one change: create uses git-sap when it is available.

- **create**: runs `git-sap new --detach <directory> HEAD` from `sourceDirectory`. The
  fast path applies only to the default start point. With a start point, the arguments become
  `new --detach -- <directory> <start>`, and git-sap passes them to `git worktree add`. Without git-sap the
  plugin runs `git worktree add --detach -- <directory> <start|HEAD>`. Worktrees are always detached.
  Branches are never created. A `branch` input only sets the start point. Any branch names such as `orch/<name>`
  come from the caller. Neither opencode's Git strategy nor this plugin creates them.
  A git-sap failure is reported and Git is not retried. Aborting the signal kills git-sap.
- **remove**: runs `git worktree remove [--force] <directory>` from the repository's common directory. Dirty worktrees
  need force. Branches are kept. A missing directory also needs force, as in the Git strategy.
- **list**: runs `git worktree list --porcelain` from `sourceDirectory`. The first entry is the
  `root`, and the other registered worktrees are `worktree` entries. Missing directories are dropped.
  This matches the Git strategy, so it reports every linked worktree of the repository, not only those made by
  git-sap. It does not read the configured worktree directory.

## Checks

```sh
bun test opencode-plugin/
```

## Not verified

- The plugin has not been loaded in opencode, and opencode's configuration has not been changed.
- `index.ts` imports `@opencode/plugin`. The opencode documentation does not say whether a local package
  installs its declared dependencies. `package.json` declares it as the documentation shows. If opencode does not install it, run
  `bun install` in this directory. The tests do not import `index.ts`.
- The types from `@opencode/plugin` were not checked against the SDK.
