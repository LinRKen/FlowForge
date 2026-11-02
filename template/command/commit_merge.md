[[ "$(git branch --show-current)" == test/* || "$(git branch --show-current)" == main ]] && \
git commit -F - <<'COMMIT_MESSAGE'
{{message/merge}}
COMMIT_MESSAGE
