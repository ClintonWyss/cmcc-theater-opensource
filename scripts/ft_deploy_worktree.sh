#!/usr/bin/env bash
# 标准化隔离工作区开发与原子发布脚本（严禁直接热编辑生产目录引发 cron 语法崩溃）
# 用法：
#   scripts/ft_deploy_worktree.sh init [branch]     # 创建隔离 worktree
#   scripts/ft_deploy_worktree.sh verify            # 在 worktree 执行全量编译 + 单测
#   scripts/ft_deploy_worktree.sh deploy [branch]   # 验证通过后 ff-only 原子切入生产目录（含 nginx 自动重载）
set -euo pipefail
SCRIPT_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PROD="${FT_DEPLOY_PROD:-${FT_BASE_DIR:-$SCRIPT_ROOT}}"
WT="${FT_DEPLOY_WT:-${PROD}-worktree}"
ACT="${1:-verify}"
BR="${2:-dev-worktree}"

case "$ACT" in
  init)
    umask 027
    [ -d "$WT" ] && git -C "$PROD" worktree remove --force "$WT" || true
    git -C "$PROD" branch -D "$BR" 2>/dev/null || true
    git -C "$PROD" worktree add -b "$BR" "$WT" main
    chmod 750 "$WT"
    echo "Ready: $WT (branch=$BR, mode=750)"
    ;;
  verify)
    cd "$WT"
    find scripts tests -name "*.py" -print0 | xargs -0 python3 -m py_compile
    python3 -m unittest discover -s tests
    echo "Verify OK"
    ;;
  deploy)
    # git-common-dir may be relative to PROD; normalize it before opening the lock.
    COMMON=$(git -C "$PROD" rev-parse --path-format=absolute --git-common-dir)
    exec 9>"$COMMON/ft-deploy.lock"
    flock -n 9 || { echo "ERROR: deployment busy" >&2; exit 75; }
    if [ -n "$(git -C "$PROD" status --porcelain --untracked-files=all)" ]; then
      echo "ERROR: production has tracked or untracked changes; refusing deployment." >&2
      exit 1
    fi
    cd "$WT"
    find scripts tests -name "*.py" -print0 | xargs -0 python3 -m py_compile
    python3 -m unittest discover -s tests
    if [ -n "$(git -C "$WT" status --porcelain)" ]; then
      echo "ERROR: worktree has uncommitted changes; commit first." >&2
      exit 1
    fi
    # Verification can take minutes; recheck immediately before touching production.
    if [ -n "$(git -C "$PROD" status --porcelain --untracked-files=all)" ]; then
      echo "ERROR: production changed during verification; refusing deployment." >&2
      exit 1
    fi
    OLD_HEAD=$(git -C "$PROD" rev-parse HEAD)
    CUR_BR=$(git -C "$WT" rev-parse --abbrev-ref HEAD)
    git -C "$PROD" merge --ff-only --no-overwrite-ignore "$CUR_BR"
    NEW_HEAD=$(git -C "$PROD" rev-parse HEAD)
    echo "Deployed $CUR_BR -> main (ff-only: ${OLD_HEAD:0:7}..${NEW_HEAD:0:7})"
    if git -C "$PROD" diff --name-only "$OLD_HEAD" "$NEW_HEAD" | grep -qE '^nginx-public/'; then
      if docker ps --format '{{.Names}}' | grep -qx cloud-auto-save-x; then
        if docker exec cloud-auto-save-x nginx -t && docker exec cloud-auto-save-x nginx -s reload; then
          echo "Reloaded cloud-auto-save-x nginx after nginx-public/ update"
        else
          echo "ERROR: nginx -t/reload failed; rolling back main to ${OLD_HEAD:0:7}" >&2
          # Preserve external writes. read-tree -m -u refuses conflicting local
          # changes; CAS the ref only when the deployed head is still current.
          if [ "$(git -C "$PROD" rev-parse HEAD)" != "$NEW_HEAD" ] ||
             [ -n "$(git -C "$PROD" status --porcelain --untracked-files=all)" ]; then
            echo "ERROR: production changed externally; automatic rollback refused." >&2
            exit 1
          fi
          git -C "$PROD" read-tree -m -u "$NEW_HEAD" "$OLD_HEAD"
          git -C "$PROD" update-ref HEAD "$OLD_HEAD" "$NEW_HEAD"
          docker exec cloud-auto-save-x nginx -s reload 2>/dev/null || true
          exit 1
        fi
      fi
    fi
    cd "$PROD"
    git -C "$PROD" worktree remove "$WT" 2>/dev/null || true
    git -C "$PROD" worktree prune 2>/dev/null || true
    if [ "$CUR_BR" != "main" ]; then
      git -C "$PROD" branch -d "$CUR_BR" 2>/dev/null || true
    fi
    echo "Cleaned up worktree $WT"
    ;;
  *)
    echo "Usage: $0 {init [branch]|verify|deploy}" >&2
    exit 1
    ;;
esac
