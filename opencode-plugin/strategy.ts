// Git worktree strategy for opencode that creates checkouts with git-sap.
//
// This module has no dependencies, so the tests can import it without
// opencode's plugin SDK. index.ts adapts it to opencode's plugin API.
//
// Semantics follow opencode's bundled "git" strategy (Worktree.Git in
// opencode 2.6.6):
//   create  git worktree add --detach -- <directory> <branch|HEAD>
//           (never creates a branch; a branch argument is only a start point)
//   remove  git worktree remove [--force] <directory>
//           (run from the repository's common directory; keeps branches)
//   list    git worktree list --porcelain, first entry as "root", the rest as
//           "worktree", entries whose directories are gone are dropped
// The only change is that create runs "git-sap new" when it is available.
import { spawn } from "node:child_process"
import { accessSync, constants, existsSync, realpathSync, statSync } from "node:fs"
import { homedir } from "node:os"
import { delimiter, isAbsolute, join, resolve } from "node:path"

export interface SapOptions {
  /** Path or command name of git-sap. Defaults to "git-sap" on PATH, then ~/projects/sap-linux/git-sap. */
  sapPath?: string
  /** Extra environment for git-sap, git and postCreate commands. */
  env?: Record<string, string>
  /** Commands (argv arrays) run in each new worktree after creation. */
  postCreate?: string[][]
}

export interface StrategyContext {
  readonly signal: AbortSignal
}

export interface WorktreeCreateInput {
  readonly sourceDirectory: string
  readonly directory: string
  readonly branch?: string
}

export interface WorktreeRemoveInput {
  readonly directory: string
  readonly force: boolean
}

export interface WorktreeListEntry {
  readonly directory: string
  readonly type: "root" | "worktree"
}

export interface WorktreeDefinition {
  readonly id: string
  create(input: WorktreeCreateInput, context: StrategyContext): Promise<{ directory: string }>
  remove(input: WorktreeRemoveInput, context: StrategyContext): Promise<void>
  list(sourceDirectory: string, context: StrategyContext): Promise<readonly WorktreeListEntry[]>
}

/** Failure that opencode should report as a Worktree.OperationError. */
export class StrategyError extends Error {
  readonly forceRequired: boolean

  constructor(message: string, options: { forceRequired?: boolean } = {}) {
    super(message)
    this.name = "StrategyError"
    this.forceRequired = options.forceRequired ?? false
  }
}

export const STRATEGY_ID = "sap"

// The same text opencode's Git strategy uses to ask for force.
const DIRTY = /contains modified or untracked files|is dirty/i
const OPTION_NAMES = new Set(["sapPath", "env", "postCreate"])

export function parseOptions(raw: unknown): SapOptions {
  if (raw === undefined || raw === null) return {}
  if (typeof raw !== "object" || Array.isArray(raw)) throw new Error("sap worktree options must be an object")
  const input = raw as Record<string, unknown>
  for (const key of Object.keys(input)) {
    if (!OPTION_NAMES.has(key)) throw new Error("unknown sap worktree option: " + key)
  }
  const options: { -readonly [K in keyof SapOptions]: SapOptions[K] } = {}
  if (input.sapPath !== undefined) {
    if (typeof input.sapPath !== "string" || input.sapPath === "") {
      throw new Error("sap worktree option sapPath must be a non-empty string")
    }
    options.sapPath = input.sapPath
  }
  if (input.env !== undefined) {
    const env = input.env
    if (typeof env !== "object" || env === null || Array.isArray(env)) {
      throw new Error("sap worktree option env must be an object of strings")
    }
    const record: Record<string, string> = {}
    for (const [name, value] of Object.entries(env)) {
      if (typeof value !== "string") throw new Error("sap worktree env." + name + " must be a string")
      record[name] = value
    }
    options.env = record
  }
  if (input.postCreate !== undefined) {
    if (!Array.isArray(input.postCreate)) throw new Error("sap worktree option postCreate must be an array of argv arrays")
    options.postCreate = input.postCreate.map((argv, index) => {
      if (!Array.isArray(argv) || argv.length === 0 || argv.some((part) => typeof part !== "string" || part === "")) {
        throw new Error("sap worktree postCreate[" + index + "] must be a non-empty array of strings")
      }
      return [...argv] as string[]
    })
  }
  return options
}

function isExecutable(path: string): boolean {
  try {
    if (!statSync(path).isFile()) return false
    accessSync(path, constants.X_OK)
    return true
  } catch {
    return false
  }
}

function isDirectory(path: string): boolean {
  try {
    return statSync(path).isDirectory()
  } catch {
    return false
  }
}

function onPath(name: string, pathValue: string): string | undefined {
  for (const dir of pathValue.split(delimiter)) {
    if (dir === "") continue
    const candidate = join(dir, name)
    if (isExecutable(candidate)) return candidate
  }
  return undefined
}

/** Finds git-sap: sapPath (or "git-sap" on PATH), then ~/projects/sap-linux/git-sap. */
export function findSap(sapPath?: string, pathValue: string = process.env.PATH ?? ""): string | undefined {
  if (sapPath !== undefined) {
    if (sapPath.includes("/")) {
      const absolute = resolve(sapPath)
      if (isExecutable(absolute)) return absolute
      console.warn("sap worktree: sapPath " + sapPath + " is not executable; using git worktree add")
      return undefined
    }
    return onPath(sapPath, pathValue)
  }
  return onPath("git-sap", pathValue) ?? (isExecutable(join(homedir(), "projects", "sap-linux", "git-sap")) ? join(homedir(), "projects", "sap-linux", "git-sap") : undefined)
}

interface RunResult {
  readonly code: number | null
  readonly signal: NodeJS.Signals | null
  readonly stdout: string
  readonly stderr: string
}

function abortError(signal: AbortSignal): Error {
  return signal.reason instanceof Error ? signal.reason : new Error("worktree operation was aborted")
}

/** Runs a command and collects its output. Aborting the signal kills the child. */
function run(command: string, args: readonly string[], options: {
  cwd: string
  env: NodeJS.ProcessEnv
  signal: AbortSignal
}): Promise<RunResult> {
  return new Promise((resolvePromise, reject) => {
    if (options.signal.aborted) return reject(abortError(options.signal))
    if (!isDirectory(options.cwd)) return reject(new StrategyError(options.cwd + " is not a directory"))
    const child = spawn(command, [...args], {
      cwd: options.cwd,
      env: options.env,
      stdio: ["ignore", "pipe", "pipe"],
      windowsHide: true,
    })
    let stdout = ""
    let stderr = ""
    child.stdout.setEncoding("utf8")
    child.stderr.setEncoding("utf8")
    child.stdout.on("data", (chunk: string) => { stdout += chunk })
    child.stderr.on("data", (chunk: string) => { stderr += chunk })
    const onAbort = () => { child.kill("SIGTERM") }
    options.signal.addEventListener("abort", onAbort, { once: true })
    let settled = false
    const settle = (action: () => void) => {
      if (settled) return
      settled = true
      options.signal.removeEventListener("abort", onAbort)
      action()
    }
    child.once("error", (error) => settle(() => reject(error)))
    child.once("close", (code, signal) => settle(() => {
      if (options.signal.aborted) return reject(abortError(options.signal))
      resolvePromise({ code, signal, stdout, stderr })
    }))
  })
}

function failureText(result: RunResult, fallback: string): string {
  const text = result.stderr.trim() || result.stdout.trim()
  if (text) return text
  if (result.signal) return fallback + ": killed by " + result.signal
  return fallback + " (exit " + String(result.code) + ")"
}

function childEnv(options: SapOptions): NodeJS.ProcessEnv {
  return { ...process.env, ...options.env }
}

function isRelativeCommandPath(command: string): boolean {
  return command.includes("/") && !isAbsolute(command)
}

async function runPostCreate(options: SapOptions, directory: string, context: StrategyContext): Promise<void> {
  for (const argv of options.postCreate ?? []) {
    const [command, ...args] = argv
    const relative = isRelativeCommandPath(command)
    // Projects without this script skip it; it is not an error.
    if (relative && !existsSync(join(directory, command))) continue
    const label = argv.join(" ")
    try {
      const program = relative ? join(directory, command) : command
      const result = await run(program, args, { cwd: directory, env: childEnv(options), signal: context.signal })
      if (result.code !== 0) {
        console.warn("sap worktree: postCreate \"" + label + "\" failed: " + failureText(result, "exit"))
      }
    } catch (error) {
      if (context.signal.aborted) throw error
      console.warn("sap worktree: postCreate \"" + label + "\" did not start: " + (error instanceof Error ? error.message : String(error)))
    }
  }
}

async function create(options: SapOptions, input: WorktreeCreateInput, context: StrategyContext) {
  const sourceDirectory = resolve(input.sourceDirectory)
  const directory = resolve(sourceDirectory, input.directory)
  const ref = input.branch && input.branch !== "" ? input.branch : "HEAD"
  if (ref.startsWith("-")) throw new StrategyError("invalid start point: " + ref)
  const env = childEnv(options)
  const sap = findSap(options.sapPath)
  if (sap) {
    // The fast path is "new --detach <path> HEAD". Other start points make
    // git-sap pass the arguments to git worktree add unchanged.
    const args = ref === "HEAD"
      ? ["new", "--detach", directory, "HEAD"]
      : ["new", "--detach", "--", directory, ref]
    const result = await run(sap, args, { cwd: sourceDirectory, env, signal: context.signal })
    if (result.code !== 0 || result.signal) {
      throw new StrategyError(failureText(result, "git-sap new failed"))
    }
  } else {
    const result = await run("git", ["worktree", "add", "--detach", "--", directory, ref], {
      cwd: sourceDirectory,
      env,
      signal: context.signal,
    })
    if (result.code !== 0 || result.signal) {
      throw new StrategyError(failureText(result, "git worktree add failed"))
    }
  }
  if (!isDirectory(directory)) throw new StrategyError("the worktree was not created at " + directory)
  await runPostCreate(options, directory, context)
  return { directory: realpathSync(directory) }
}

async function remove(options: SapOptions, input: WorktreeRemoveInput, context: StrategyContext): Promise<void> {
  const directory = resolve(input.directory)
  if (!existsSync(directory)) {
    // Nothing is left on disk. Asking for force matches opencode's Git strategy.
    if (input.force) return
    throw new StrategyError(
      "Cannot check " + directory + " for changes because its repository is missing",
      { forceRequired: true },
    )
  }
  const env = childEnv(options)
  const common = await run("git", ["rev-parse", "--path-format=absolute", "--git-common-dir"], {
    cwd: directory,
    env,
    signal: context.signal,
  })
  if (common.code !== 0 || common.signal) {
    throw new StrategyError(failureText(common, directory + " is not a Git worktree"))
  }
  // Run from the common Git directory so the worktree being removed is not the cwd.
  const commonDirectory = common.stdout.trim()
  const args = ["worktree", "remove", ...(input.force ? ["--force"] : []), directory]
  const result = await run("git", args, { cwd: commonDirectory, env, signal: context.signal })
  if (result.code !== 0 || result.signal) {
    const message = failureText(result, "git worktree remove failed")
    throw new StrategyError(message, { forceRequired: DIRTY.test(message) })
  }
}

async function list(options: SapOptions, sourceDirectory: string, context: StrategyContext): Promise<readonly WorktreeListEntry[]> {
  const root = resolve(sourceDirectory)
  const result = await run("git", ["worktree", "list", "--porcelain"], {
    cwd: root,
    env: childEnv(options),
    signal: context.signal,
  })
  if (result.code !== 0 || result.signal) {
    throw new StrategyError(failureText(result, "git worktree list failed"))
  }
  const paths = result.stdout
    .split("\n")
    .filter((line) => line.startsWith("worktree "))
    .map((line) => line.slice("worktree ".length))
  const seen = new Set<string>()
  const entries: WorktreeListEntry[] = []
  paths.forEach((path, index) => {
    if (!isDirectory(path)) return
    const real = realpathSync(path)
    if (seen.has(real)) return
    seen.add(real)
    entries.push({ directory: real, type: index === 0 ? "root" : "worktree" })
  })
  return entries
}

/** Builds the strategy from plugin options. Throws when the options are invalid. */
export function makeStrategy(rawOptions: unknown = {}): WorktreeDefinition {
  const options = parseOptions(rawOptions)
  return {
    id: STRATEGY_ID,
    create: (input, context) => create(options, input, context),
    remove: (input, context) => remove(options, input, context),
    list: (sourceDirectory, context) => list(options, sourceDirectory, context),
  }
}
