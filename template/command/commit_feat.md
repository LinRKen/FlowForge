[[ "$(git branch --show-current)" == feat/* ]] && \
git add -- <文件路径列表> && \
git commit -F - <<'COMMIT_MESSAGE'
{{message/feat}}
COMMIT_MESSAGE
