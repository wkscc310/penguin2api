#!/usr/bin/env bash
# 一键推送到 GitHub：./push_to_github.sh <PAT> [repo] [public|private]
# PAT 需要 repo 权限（classic）或 fine-grained 的 Contents: Read and write
set -e
PAT="${1:?用法: ./push_to_github.sh <GITHUB_PAT> [repo] [public|private]}"
REPO="${2:-penguin2api}"
VIS="${3:-public}"

USER=$(curl -s -H "Authorization: Bearer $PAT" https://api.github.com/user \
  | python3 -c "import json,sys;print(json.load(sys.stdin).get('login',''))")
[ -z "$USER" ] && { echo "❌ Token 无效"; exit 1; }
echo "→ 账号: $USER"

curl -s -X POST -H "Authorization: Bearer $PAT" -H "Accept: application/vnd.github+json" \
  https://api.github.com/user/repos \
  -d "{\"name\":\"$REPO\",\"private\":$([ "$VIS" = private ] && echo true || echo false),\"description\":\"Penguin2API — 账号池管理面板 + OpenAI 兼容网关(MMSP 协议转换)\"}" \
  | python3 -c "import json,sys;d=json.load(sys.stdin);print('→ 仓库:', d.get('html_url') or d.get('message'))"

git remote remove origin 2>/dev/null || true
git remote add origin "https://${USER}:${PAT}@github.com/${USER}/${REPO}.git"
git push -u origin HEAD --tags
git remote set-url origin "https://github.com/${USER}/${REPO}.git"
echo "✅ 完成: https://github.com/${USER}/${REPO}（remote 中的 token 已清除）"
