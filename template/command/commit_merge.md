[[ "$(git branch --show-current)" == "<target_branch>" ]] && \
git commit -F - <<'COMMIT_MESSAGE'
{{message/merge}}
COMMIT_MESSAGE
