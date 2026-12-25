import { afterAll, describe, expect, test } from "bun:test"
import { spawnSync } from "node:child_process"
import { existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync, chmodSync } from "node:fs"
import { join } from "node:path"
import { findSap, makeStrategy, parseOptions, StrategyError, type WorktreeDefinition } from "./strategy.ts"

// Real git-sap built by "blood build --release -o git-sap" in the repository root.
const realSap = [process.env.SAP_PLUGIN_TEST_SAP, join(import.meta.dir, "..", "git-sap")]
  .find((path): path is string => path !== undefined && existsSync(path))
const withRealSap = realSap ? test : test.skip

// Scratch space on the btrfs volume, as the repository's test notes require.
mkdirSync("/tmp/opencode", { recursive: true })
const scratch = mkdtempSync("/tmp/opencode/sap-replay/scratch/sap-plugin-test-")

const gitEnv = {
  ...process.env,
  GIT_CONFIG_GLOBAL: "/dev/null",
  GIT_CONFIG_NOSYSTEM: "1",
  GIT_AUTHOR_NAME: "sap plugin test",
  GIT_AUTHOR_EMAIL: "sap-plugin-test@example.invalid",
  GIT_COMMITTER_NAME: "sap plugin test",
  GIT_COMMITTER_EMAIL: "sap-plugin-test@example.invalid",
}

function git(cwd: string, ...args: string[]): string {
  const result = spawnSync("git", args, { cwd, env: gitEnv, encoding: "utf8" })
  if (result.status !== 0) throw new Error("git " + args.join(" ") + " failed: " + result.stderr)
  return result.stdout
}

let counter = 0
function makeRepo(): string {
  const repo = join(scratch, "repo-" + ++counter)
  mkdirSync(join(repo, "src"), { recursive: true })
  mkdirSync(join(repo, "scripts"), { recursive: true })
  writeFileSync(join(repo, "README.md"), "# repo\n")
  writeFileSync(join(repo, "src", "main.txt"), "main\n")
  writeFileSync(join(repo, "scripts", "forge"), "#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$PWD/forged.txt\"\n")
  chmodSync(join(repo, "scripts", "forge"), 0o755)
  git(repo, "init", "-q", "-b", "main")
  git(repo, "add", "-A")
  git(repo, "commit", "-q", "-m", "initial")
  return repo
}

// A stand-in for git-sap: records its arguments, then behaves like the
// fast path would (git worktree add with the same arguments).
function fakeSap(name: string, body: string): string {
  const path = join(scratch, name)
  writeFileSync(path, "#!/bin/sh\n" + body + "\n")
  chmodSync(path, 0o755)
  return path
}

function passThroughSap(logName: string): string {
  const log = join(scratch, logName)
  return fakeSap("fake-sap-" + logName, "printf '%s\\n' \"$@\" > '" + log + "'\nshift\nexec git worktree add \"$@\"")
}

const context = () => ({ signal: new AbortController().signal })

function porcelainHead(path: string): string {
  return git(path, "rev-parse", "HEAD").trim()
}

afterAll(() => {
  rmSync(scratch, { recursive: true, force: true })
})

describe("parseOptions", () => {
  test("accepts the documented options", () => {
    expect(parseOptions({ sapPath: "/x/git-sap", env: { A: "1" }, postCreate: [["make", "seed"]] })).toEqual({
      sapPath: "/x/git-sap",
      env: { A: "1" },
      postCreate: [["make", "seed"]],
    })
    expect(parseOptions(undefined)).toEqual({})
  })

  test("rejects malformed options", () => {
    expect(() => parseOptions({ sapPath: "" })).toThrow("sapPath")
    expect(() => parseOptions({ env: { A: 1 } })).toThrow("env.A")
    expect(() => parseOptions({ postCreate: "make" })).toThrow("postCreate")
    expect(() => parseOptions({ postCreate: [[]] })).toThrow("postCreate[0]")
    expect(() => parseOptions({ sapPth: "typo" })).toThrow("unknown sap worktree option")
  })
})

describe("findSap", () => {
  test("an explicit missing path resolves to nothing", () => {
    expect(findSap(join(scratch, "no-such-git-sap"))).toBeUndefined()
  })

  test("an explicit executable path is returned", () => {
    const path = fakeSap("exists-git-sap", "exit 0")
    expect(findSap(path)).toBe(path)
  })

  test("a bare name is searched on the given PATH", () => {
    const dir = join(scratch, "pathdir")
    mkdirSync(dir, { recursive: true })
    const path = join(dir, "named-git-sap")
    writeFileSync(path, "#!/bin/sh\nexit 0\n")
    chmodSync(path, 0o755)
    expect(findSap("named-git-sap", dir)).toBe(path)
    expect(findSap("absent-git-sap", dir)).toBeUndefined()
  })
})

describe("create through git-sap", () => {
  test("uses git-sap new --detach <path> HEAD when no start point is given", async () => {
    const repo = makeRepo()
    const log = join(scratch, "args-head.txt")
    const strategy = makeStrategy({ sapPath: passThroughSap("args-head.txt") })
    const destination = join(scratch, "wt-head")
    const created = await strategy.create({ sourceDirectory: repo, directory: destination }, context())
    expect(readFileSync(log, "utf8")).toBe(["new", "--detach", destination, "HEAD", ""].join("\n"))
    expect(created.directory).toBe(realpathSync(destination))
    expect(spawnSync("git", ["symbolic-ref", "-q", "HEAD"], { cwd: destination, env: gitEnv }).status).not.toBe(0)
    expect(porcelainHead(destination)).toBe(porcelainHead(repo))
    expect(git(repo, "branch", "--list").trim()).toBe("* main")
  })

  test("passes a start point as git worktree add arguments and creates no branch", async () => {
    const repo = makeRepo()
    git(repo, "branch", "feature")
    writeFileSync(join(repo, "src", "main.txt"), "changed on main\n")
    git(repo, "commit", "-q", "-am", "second")
    const log = join(scratch, "args-start.txt")
    const strategy = makeStrategy({ sapPath: passThroughSap("args-start.txt") })
    const destination = join(scratch, "wt-start")
    await strategy.create({ sourceDirectory: repo, directory: destination, branch: "feature" }, context())
    expect(readFileSync(log, "utf8")).toBe(["new", "--detach", "--", destination, "feature", ""].join("\n"))
    expect(porcelainHead(destination)).toBe(git(repo, "rev-parse", "feature").trim())
    expect(git(repo, "branch", "--list").trim().split("\n").map((line) => line.trim())).toEqual(["feature", "* main"])
  })

  test("falls back to plain git worktree add when git-sap is missing", async () => {
    const repo = makeRepo()
    const strategy = makeStrategy({ sapPath: join(scratch, "absent", "git-sap") })
    const destination = join(scratch, "wt-fallback")
    await strategy.create({ sourceDirectory: repo, directory: destination }, context())
    expect(readFileSync(join(destination, "src", "main.txt"), "utf8")).toBe("main\n")
    expect(git(destination, "status", "--porcelain")).toBe("")
  })

  test("a failing git-sap is reported and Git is not retried", async () => {
    const repo = makeRepo()
    const strategy = makeStrategy({ sapPath: fakeSap("failing-sap", "echo boom >&2\nexit 3") })
    const destination = join(scratch, "wt-failed")
    const error = await strategy.create({ sourceDirectory: repo, directory: destination }, context()).catch((e) => e)
    expect(error).toBeInstanceOf(Error)
    expect(String(error.message)).toContain("boom")
    expect(existsSync(destination)).toBe(false)
  })

  test("aborting create kills git-sap", async () => {
    const repo = makeRepo()
    const strategy = makeStrategy({ sapPath: fakeSap("slow-sap", "exec sleep 30") })
    const controller = new AbortController()
    const started = Date.now()
    setTimeout(() => controller.abort(new Error("cancelled by test")), 150)
    const error = await strategy
      .create({ sourceDirectory: repo, directory: join(scratch, "wt-aborted") }, { signal: controller.signal })
      .catch((e) => e)
    expect(String(error.message)).toContain("cancelled by test")
    expect(Date.now() - started).toBeLessThan(10_000)
  })

  test("postCreate runs in the new worktree, skips missing relative scripts and logs failures", async () => {
    const repo = makeRepo()
    const strategy = makeStrategy({
      sapPath: passThroughSap("post-args.txt"),
      env: { SAP_PLUGIN_MARK: "from-env" },
      postCreate: [
        ["scripts/forge", "seed"],
        ["scripts/absent", "never"],
        ["sh", "-c", "exit 4"],
        ["sh", "-c", "printf %s \"$SAP_PLUGIN_MARK\" > mark.txt"],
      ],
    })
    const warnings: string[] = []
    const original = console.warn
    console.warn = (...parts: unknown[]) => { warnings.push(parts.join(" ")) }
    let destination = ""
    try {
      destination = join(scratch, "wt-post")
      await strategy.create({ sourceDirectory: repo, directory: destination }, context())
    } finally {
      console.warn = original
    }
    expect(readFileSync(join(destination, "forged.txt"), "utf8")).toBe("seed\n")
    expect(existsSync(join(destination, "scripts", "absent"))).toBe(false)
    expect(readFileSync(join(destination, "mark.txt"), "utf8")).toBe("from-env")
    expect(warnings.some((line) => line.includes("sh -c exit 4"))).toBe(true)
    expect(warnings.some((line) => line.includes("absent"))).toBe(false)
  })
})

describe("list", () => {
  test("reports the root first, then linked worktrees, and drops directories that are gone", async () => {
    const repo = makeRepo()
    const strategy = makeStrategy({})
    const first = join(scratch, "list-a")
    const second = join(scratch, "list-b")
    git(repo, "worktree", "add", "--detach", first, "HEAD")
    git(repo, "worktree", "add", "--detach", second, "HEAD")
    const entries = await strategy.list(join(repo, "src"), context())
    expect(entries.map((entry) => entry.type)).toEqual(["root", "worktree", "worktree"])
    expect(entries[0].directory).toBe(realpathSync(repo))
    expect(entries.map((entry) => entry.directory)).toContain(realpathSync(first))
    rmSync(second, { recursive: true, force: true })
    const after = await strategy.list(repo, context())
    expect(after.map((entry) => entry.directory)).not.toContain(join(scratch, "list-b"))
    expect(after.length).toBe(2)
  })

  test("fails outside a repository", async () => {
    const outside = join(scratch, "not-a-repo")
    mkdirSync(outside, { recursive: true })
    await expect(makeStrategy({}).list(outside, context())).rejects.toBeInstanceOf(StrategyError)
  })
})

describe("remove", () => {
  test("removes a clean worktree and keeps its branch", async () => {
    const repo = makeRepo()
    git(repo, "branch", "keep-me")
    const strategy: WorktreeDefinition = makeStrategy({})
    const destination = join(scratch, "rm-clean")
    git(repo, "worktree", "add", destination, "keep-me")
    await strategy.remove({ directory: destination, force: false }, context())
    expect(existsSync(destination)).toBe(false)
    expect(git(repo, "branch", "--list", "keep-me").trim()).toBe("keep-me")
    expect(git(repo, "worktree", "list", "--porcelain")).not.toContain(destination)
  })

  test("a dirty worktree needs force, then is removed with force", async () => {
    const repo = makeRepo()
    const strategy = makeStrategy({})
    const destination = join(scratch, "rm-dirty")
    git(repo, "worktree", "add", "--detach", destination, "HEAD")
    writeFileSync(join(destination, "src", "main.txt"), "edited\n")
    const error = await strategy.remove({ directory: destination, force: false }, context()).catch((e) => e)
    expect(error).toBeInstanceOf(StrategyError)
    expect(error.forceRequired).toBe(true)
    expect(existsSync(destination)).toBe(true)
    await strategy.remove({ directory: destination, force: true }, context())
    expect(existsSync(destination)).toBe(false)
  })

  test("a missing directory asks for force unless forced", async () => {
    const repo = makeRepo()
    const strategy = makeStrategy({})
    const destination = join(scratch, "rm-missing")
    git(repo, "worktree", "add", "--detach", destination, "HEAD")
    rmSync(destination, { recursive: true, force: true })
    const error = await strategy.remove({ directory: destination, force: false }, context()).catch((e) => e)
    expect(error.forceRequired).toBe(true)
    await strategy.remove({ directory: destination, force: true }, context())
  })
})

describe("with the real git-sap", () => {
  withRealSap("creates, lists and removes a worktree with the same contents as git", async () => {
    const repo = makeRepo()
    writeFileSync(join(repo, "src", "main.txt"), "uncommitted edit\n")
    const strategy = makeStrategy({ sapPath: realSap })
    const destination = join(scratch, "real-sap")
    const created = await strategy.create({ sourceDirectory: repo, directory: destination }, context())
    expect(readFileSync(join(destination, "src", "main.txt"), "utf8")).toBe("main\n")
    expect(git(destination, "status", "--porcelain")).toBe("")
    expect(created.directory).toBe(realpathSync(destination))
    const listed = await strategy.list(repo, context())
    expect(listed.map((entry) => entry.directory)).toContain(realpathSync(destination))
    await strategy.remove({ directory: destination, force: false }, context())
    expect(existsSync(destination)).toBe(false)
    expect(readFileSync(join(repo, "src", "main.txt"), "utf8")).toBe("uncommitted edit\n")
  })
})
