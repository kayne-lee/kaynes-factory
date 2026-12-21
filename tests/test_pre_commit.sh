#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
HOOK_SRC="$REPO_ROOT/swarm/pre-commit"

if [[ ! -x "$HOOK_SRC" ]]; then
  echo "FAIL: $HOOK_SRC missing or not executable"
  exit 1
fi

TMP_REPO="$(mktemp -d /tmp/kaynes-factory-precommit.XXXXXX)"
trap 'rm -rf "$TMP_REPO"' EXIT

cd "$TMP_REPO"
git init -q -b main
git config user.name "Test"
git config user.email "test@example.com"
git config commit.gpgsign false
cp "$HOOK_SRC" .git/hooks/pre-commit
chmod +x .git/hooks/pre-commit

# 1. Clean commit should succeed
printf "# Hello\nSafe notes.\n" > notes.md
git add notes.md
git commit -q -m "clean commit"

# 2. Private key header should be blocked
printf "%s %s\n" "-----BEGIN OPENSSH" "PRIVATE KEY-----" > leak.txt
git add leak.txt
if git commit -q -m "should fail: private key" 2>/dev/null; then
  echo "FAIL: private key commit was not blocked"
  exit 1
fi
git reset -q HEAD leak.txt && rm -f leak.txt

# 3. GitHub token pattern should be blocked
printf "token=%s%s\n" "ghp_" "1234567890abcdef1234567890abcdef1234" > leak.txt
git add leak.txt
if git commit -q -m "should fail: github token" 2>/dev/null; then
  echo "FAIL: GitHub token commit was not blocked"
  exit 1
fi
git reset -q HEAD leak.txt && rm -f leak.txt

# 4. AWS access key pattern should be blocked
printf "aws=%s%s\n" "AKIA" "IOSFODNN7EXAMPLE" > leak.txt
git add leak.txt
if git commit -q -m "should fail: aws key" 2>/dev/null; then
  echo "FAIL: AWS key commit was not blocked"
  exit 1
fi
git reset -q HEAD leak.txt && rm -f leak.txt

# 5. .env file should be blocked even if force-added
printf "FOO=bar\n" > .env
git add -f .env
if git commit -q -m "should fail: .env" 2>/dev/null; then
  echo "FAIL: .env commit was not blocked"
  exit 1
fi
git reset -q HEAD .env && rm -f .env

echo "PASS: all pre-commit secret guard tests passed"
