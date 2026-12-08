[[ "$(git branch --show-current)" == fix/* ]] && \
git add -- <文件路径列表> && \
git commit -F - <<'COMMIT_MESSAGE'
{{message/fix}}
COMMIT_MESSAGE
