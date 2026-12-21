#!/usr/bin/env bash
set -euo pipefail
unset FACTORY_WORKSPACE  # never touch a real private vault

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
HOOK_SRC="$REPO_ROOT/swarm/pre-commit"
INSTALLER="$REPO_ROOT/swarm/install-hooks.sh"

if [[ ! -x "$HOOK_SRC" || ! -x "$INSTALLER" ]]; then
  echo "FAIL: swarm/pre-commit or swarm/install-hooks.sh missing or not executable"
  exit 1
fi

TMP_REPO="$(mktemp -d "${TMPDIR:-/tmp}/kaynes-factory-precommit.XXXXXX")"
trap 'rm -rf "$TMP_REPO"' EXIT

cd "$TMP_REPO"
git init -q -b main
git config user.name "Test"
git config user.email "test@example.com"
git config commit.gpgsign false
mkdir -p swarm
cp "$HOOK_SRC" swarm/pre-commit
cp "$INSTALLER" swarm/install-hooks.sh
chmod +x swarm/pre-commit swarm/install-hooks.sh

# 0. Installer sets up hook from main repo
bash swarm/install-hooks.sh >/dev/null
test -x .git/hooks/pre-commit

# 1. Clean commit + .env.example should succeed
printf "# Hello\nSafe notes.\n" > notes.md
printf "API_URL=http://localhost:11434\n" > .env.example
git add notes.md .env.example swarm/pre-commit swarm/install-hooks.sh
git commit -q -m "clean commit with .env.example"

# 2. Running installer from a linked worktree must still point hook to main repo
git worktree add -q .worktrees/w1 -b worker/w1
(cd .worktrees/w1 && bash swarm/install-hooks.sh >/dev/null)
LINK_TARGET="$(readlink .git/hooks/pre-commit)"
if [[ "$LINK_TARGET" == *".worktrees"* ]]; then
  echo "FAIL: hook symlink pointed into disposable worktree: $LINK_TARGET"
  exit 1
fi
git worktree remove -f .worktrees/w1
test -x .git/hooks/pre-commit

# 3. Private key header should be blocked and must not echo the secret to stderr
printf "%s %s\n" "-----BEGIN OPENSSH" "PRIVATE KEY-----" > leak.txt
git add leak.txt
ERR_OUT="$(git commit -q -m "fail: private key" 2>&1 || true)"
if [[ -z "$ERR_OUT" ]] || git log -1 --pretty=%s | grep -q "fail: private key"; then
  echo "FAIL: private key commit was not blocked"
  exit 1
fi
if echo "$ERR_OUT" | grep -q "OPENSSH PRIVATE KEY"; then
  echo "FAIL: hook leaked raw secret to stderr"
  exit 1
fi
git reset -q HEAD leak.txt && rm -f leak.txt

# 4. GitHub token pattern should be blocked
printf "token=%s%s\n" "ghp_" "1234567890abcdef1234567890abcdef1234" > leak.txt
git add leak.txt
if git commit -q -m "fail: github token" 2>/dev/null; then
  echo "FAIL: GitHub token commit was not blocked"
  exit 1
fi
git reset -q HEAD leak.txt && rm -f leak.txt

# 5. Modern sk-proj- / sk-ant- keys should be blocked
printf "key=%s%s\n" "sk-proj-" "1234567890abcdef1234567890" > leak.txt
git add leak.txt
if git commit -q -m "fail: sk-proj key" 2>/dev/null; then
  echo "FAIL: sk-proj key commit was not blocked"
  exit 1
fi
git reset -q HEAD leak.txt && rm -f leak.txt

# 6. Leading '+' diff bypass must be blocked
printf "+%s%s\n" "AKIA" "IOSFODNN7EXAMPLE" > leak.txt
git add leak.txt
if git commit -q -m "fail: leading plus aws key" 2>/dev/null; then
  echo "FAIL: leading '+' AWS key commit bypassed guard"
  exit 1
fi
git reset -q HEAD leak.txt && rm -f leak.txt

# 7. Case-insensitive sensitive filename (KEY.PEM) and .env blocked
printf "dummy\n" > KEY.PEM
git add -f KEY.PEM
if git commit -q -m "fail: KEY.PEM" 2>/dev/null; then
  echo "FAIL: KEY.PEM commit was not blocked"
  exit 1
fi
git reset -q HEAD KEY.PEM && rm -f KEY.PEM

printf "FOO=bar\n" > .env
git add -f .env
if git commit -q -m "fail: .env" 2>/dev/null; then
  echo "FAIL: .env commit was not blocked"
  exit 1
fi
git reset -q HEAD .env && rm -f .env

# 8. Deleting a previously tracked sensitive file must be allowed
printf "FOO=bar\n" > .env
git add -f .env
git commit --no-verify -q -m "seed tracked .env"
git rm -q .env
git commit -q -m "remove accidentally tracked .env"

# 9. The framework's installer protects a separate workspace repo, and a fake token is blocked there
VAULT="$TMP_REPO/my vault"
git init -q -b main "$VAULT"
git -C "$VAULT" config user.name "Test"
git -C "$VAULT" config user.email "test@example.com"
git -C "$VAULT" config commit.gpgsign false

# ui.sh warns until the workspace has the hook (a fake uv stands in for the server)
mkdir -p "$TMP_REPO/bin"
printf '#!/bin/sh\necho started\n' > "$TMP_REPO/bin/uv"
chmod +x "$TMP_REPO/bin/uv"
start_ui() { PATH="$TMP_REPO/bin:$PATH" FACTORY_WORKSPACE="$VAULT" bash "$REPO_ROOT/swarm/ui.sh" 2>&1; }
UI_OUT="$(start_ui)"
if [[ "$UI_OUT" != *"no secret-scanning"* || "$UI_OUT" != *started* ]]; then
  echo "FAIL: ui.sh did not warn about a missing hook and then start; got: $UI_OUT"
  exit 1
fi

bash swarm/install-hooks.sh "$VAULT" >/dev/null
bash swarm/install-hooks.sh "$VAULT" >/dev/null  # rerunning is fine
if [[ "$(start_ui)" != "started" ]]; then
  echo "FAIL: ui.sh warned although the hook is installed"
  exit 1
fi
printf "token=%s%s\n" "ghp_" "1234567890abcdef1234567890abcdef1234" > "$VAULT/leak.txt"
git -C "$VAULT" add leak.txt
if git -C "$VAULT" commit -q -m "fail: token in workspace" 2>/dev/null; then
  echo "FAIL: token commit in the workspace repo was not blocked"
  exit 1
fi

# 10. An existing different hook is never overwritten
rm "$VAULT/.git/hooks/pre-commit"
printf '#!/bin/sh\necho mine\n' > "$VAULT/.git/hooks/pre-commit"
if bash swarm/install-hooks.sh "$VAULT" >/dev/null 2>&1; then
  echo "FAIL: installer accepted a repo that already has another pre-commit hook"
  exit 1
fi
grep -q "echo mine" "$VAULT/.git/hooks/pre-commit"

echo "PASS: all pre-commit secret guard tests passed"
