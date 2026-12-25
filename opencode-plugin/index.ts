// opencode server plugin: creates worktrees with git-sap (see README.md).
import { Plugin, Worktree } from "@opencode/plugin"
import { makeStrategy, StrategyError, type WorktreeDefinition } from "./strategy.ts"

// Maps strategy failures to opencode's operation error so that dirty
// removals can ask for force. Other errors keep their message.
function adapt(strategy: WorktreeDefinition): WorktreeDefinition {
  const wrap = <Args extends unknown[], Result>(call: (...args: Args) => Promise<Result>) =>
    async (...args: Args): Promise<Result> => {
      try {
        return await call(...args)
      } catch (error) {
        if (error instanceof StrategyError) {
          throw new Worktree.OperationError({ message: error.message, forceRequired: error.forceRequired })
        }
        throw error
      }
    }
  return {
    id: strategy.id,
    create: wrap(strategy.create.bind(strategy)),
    remove: wrap(strategy.remove.bind(strategy)),
    list: wrap(strategy.list.bind(strategy)),
  }
}

export default Plugin.define({
  id: "sap.worktrees",
  async setup(ctx) {
    // Invalid options throw here, so the plugin fails at load instead of at create.
    const strategy = adapt(makeStrategy(ctx.options))
    await ctx.worktree.transform((editor) => {
      editor.add(strategy)
    })
  },
})
