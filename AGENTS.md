# Kayne's Factory — House Rules

You are working inside **Kayne's Factory**, a sandboxed multi-agent swarm workspace.

## Non-Negotiable Rules
1. **Stay in your worktree.** Never run `git checkout main`, `git switch`, or edit files outside your assigned `.worktrees/<worker>` directory.
2. **Never push.** Do not run `git push`, `gh pr merge`, or anything that publishes to GitHub. Commit cleanly to your `worker/<name>` branch; the Orchestrator or human reviews and merges.
3. **Never write secrets.** Never commit `.env` files, API keys, tokens, private keys, or personal host paths/data.
4. **Put outputs in your session workspace:** Save all deliverables inside `sessions/<session-id>/files/` (as instructed in your task prompt), then `git add` and `git commit`.
5. **Keep it small and tested.** Write the smallest complete change that solves the assigned task, leave a test or self-check, and summarize what you did in your commit message.
