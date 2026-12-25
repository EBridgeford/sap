> [!CAUTION]
> **This is a personal fork for my own use. Nobody else should ever use this.** It’s a Linux port of [rtzll/sap](https://github.com/rtzll/sap) that I bent until it fit one machine. It has a Linux test suite, which proves it works on exactly that machine. It has no releases, no support and no promises. It will happily eat your worktrees, and I’ll be too busy to notice. If you want Sap, use [the real one](https://github.com/rtzll/sap). All the good ideas below are Christian Rotzoll’s; the bugs are mine.

# Sap

**Git worktrees that share disk space and keep edits separate.** Written in [Blood](https://blood-lang.org/). Upstream Sap targets Apple Silicon Macs and APFS. This fork targets Linux on btrfs or XFS, using `FICLONE` reflinks and `FIDEDUPERANGE`.

[Build on Linux](#build-on-linux) · [Commands](#commands) · [Development](docs/development.md) · [Upstream](https://github.com/rtzll/sap)

> [!NOTE]
> **Sap is early pre-alpha.** Commands and flags may change. Use Sap with [trusted local repositories](docs/development.md#safety-limits).

Give a coding agent a clean checkout while you keep working:

```sh
git sap new -b feature/auth
```

In a repo called `orchard`, this creates `../orchard-feature-auth` on a new branch at `HEAD`. Your uncommitted changes stay in `orchard`.

## Why it uses less space

Git worktrees already share history. Sap uses copy-on-write clones (reflinks) to share the disk blocks behind unchanged files, too. Edit either file and the filesystem stores the changed blocks separately.

<!-- upstream's diagram and numbers are from APFS on macOS -->
![Git writes two sets of blocks for the same file. With Sap, main and feature/auth have separate files backed by one set of APFS blocks.](docs/worktrees.svg)

Sap checks each clone against the requested commit [in parallel](docs/benchmark.md#spreading-file-work-across-directories). Git supplies any files that differ or are missing from your current worktree.

Here’s what a second worktree cost on [Pulumi’s docs](docs/benchmark.md#pulumi-docs) (14,811 files):

| Tool | Create + first `git status` | Extra disk space |
| --- | ---: | ---: |
| Git | 5.11 s | 1,230 MiB |
| [Twig](https://github.com/leostera/git-twig) | 3.41 s | 2.05 MiB |
| **Sap** | **1.38 s** | **2.05 MiB** |

Upstream’s medians of six runs on an M1 Pro with prewarming off, not measured on this fork. Git can be faster on [small repositories](docs/benchmark.md#time-to-a-clean-worktree).

## Build on Linux

With Nix:

```sh
nix build github:EBridgeford/sap        # result/bin/git-sap
nix flake check                         # build, unit tests and the sandboxable integration tests
```

Without Nix, you’ll need Git, Clang, ld.lld and [Blood](https://github.com/anomalyco/blood#get-started) 0.0.23:

```sh
blood pkg fetch
blood build --release -o "$HOME/.local/bin/git-sap"
git sap -h
```
## Commands

| Task | Command |
| --- | --- |
| Start a branch in a sibling folder | `git sap new -b feature/auth` |
| Start a branch from `origin/main` | `git sap new -b feature/ui ../ui origin/main` |
| [Clone an ignored directory](docs/development.md#including-ignored-directories) | `git sap new -b fix/ui --include node_modules` |
| Choose a folder | `git sap new -b fix/login ../login` |
| Try an idea without a branch | `git sap new --detach ../experiment` |
| List worktrees | `git sap list` |
| Remove a worktree and keep its branch | `git sap remove ../login` |
| Reopen that branch in a worktree | `git sap new ../login fix/login` |
| Share unchanged files with a Git-written checkout (Linux) | `git sap dedupe ../login` |

`git sap add` is an alias for `new`. Each checkout is an ordinary Git worktree. Git handles `list` and `remove`, including its usual checks for uncommitted changes.

**For file sharing**, let Sap create a new folder on the same reflink filesystem (btrfs or XFS; another btrfs subvolume of the same filesystem works). You can start from `HEAD` (the default), a branch, a tag or a commit ID. Sap [leaves unsupported checkouts to Git](docs/development.md#when-sap-uses-git), then [shares what it can afterwards](docs/development.md#sharing-after-git-writes-the-checkout).

Set `SAP_TRACE=1` to see how many files Sap cloned or why it fell back to Git.

`--include` always copies from your current worktree, even when starting from another commit. Check for secrets and stale dependencies. Repeat the flag for more directories. If Sap can’t include them all, it stops before registration.

**[Prewarming](docs/development.md#prewarming) is macOS-only and refused on Linux.** Upstream: With Git 2.54 or later, `git sap warm main` installs a local Git hook to keep one spare checkout of `main` ready. `git sap cool` removes the hook and spare.

Sap was inspired by [git-twig](https://github.com/leostera/git-twig). This fork is a Linux port of [Sap by Christian Rotzoll](https://github.com/rtzll/sap).

## License

[MIT](LICENSE) © 2026 Christian Rotzoll. See [third-party notices](THIRD_PARTY_NOTICES.txt).
