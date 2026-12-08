[[ "$(git branch --show-current)" == test/* ]] && \
git add -- <文件路径列表> && \
git commit -F - <<'COMMIT_MESSAGE'
{{message/test}}
COMMIT_MESSAGE
