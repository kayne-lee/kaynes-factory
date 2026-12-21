# Kayne's Factory — House Rules

You are working inside **Kayne's Factory**, a public repository for sandboxed multi-agent swarms.

## Non-Negotiable Rules
1. **Stay in your worktree.** Never run `git checkout main`, `git switch`, or edit files outside your assigned `.worktrees/<worker>` directory.
2. **Never push.** Do not run `git push`, `gh pr merge`, or anything that publishes to GitHub. Commit cleanly to your `worker/<name>` branch; a human reviews and merges.
3. **Never write secrets.** This repo is public. Never commit `.env` files, API keys, tokens, private keys, or personal host paths/data.
4. **Put outputs in the right room:**
   - `ideas/` — brainstorms, pitches, specs
   - `research/` — web research notes, comparisons, summaries
   - `experiments/` — quick spikes and throwaway prototypes
   - `projects/` — small apps, tools, and features
5. **Keep it small and tested.** Write the smallest complete change that solves the assigned task, leave a test or self-check, and summarize what you did in your commit message.
