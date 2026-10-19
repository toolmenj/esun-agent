#!/bin/sh
# 容器啟動：設定 git（身分、push 認證），再執行指令（預設 tools/scheduler.py）。
# 金鑰只從環境變數或掛載的檔案讀取，不寫進 repo；git 全域設定放在 HOME（data/home，不進 git）。
set -e

mkdir -p "$HOME"
git config --global --replace-all safe.directory /app
git config --global user.name "${RUNNER_GIT_NAME:-esun-runner}"
git config --global user.email "${RUNNER_GIT_EMAIL:-esun-runner@users.noreply.github.com}"
git config --global pull.ff only

if [ -f /run/secrets/deploy_key ]; then
    # 建議：repo 的 deploy key（只對這個 repo 有寫入權）
    export GIT_SSH_COMMAND="ssh -i /run/secrets/deploy_key -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=$HOME/.ssh_known_hosts"
    git remote set-url origin git@github.com:toolmenj/esun-agent.git
elif [ -n "$GITHUB_TOKEN" ]; then
    # 備案：token。credential helper 在執行時才讀環境變數，token 不會落到 .git/config
    git config --global credential.helper '!f() { echo username=x-access-token; echo "password=${GITHUB_TOKEN}"; }; f'
fi

echo "esun-runner: $(date '+%Y-%m-%d %H:%M:%S %Z')  branch=$(git -C /app branch --show-current)  head=$(git -C /app rev-parse --short HEAD)"
exec "$@"
