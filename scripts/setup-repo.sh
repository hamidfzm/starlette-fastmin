#!/usr/bin/env bash
# Applies what a GitHub template cannot copy: merge settings, unused features
# off, labels, security features and the main branch ruleset. Safe to rerun.
#
# Usage: scripts/setup-repo.sh [owner/repo] [extra required check]...
# The ruleset always requires the template's own CI checks; pass the names of
# any jobs you add to ci.yml as extra required checks. Checks already required
# stay required on a rerun; drop one in the repo's ruleset settings.
set -euo pipefail

repo=${1:-$(gh repo view --json nameWithOwner -q .nameWithOwner)}
[ $# -gt 0 ] && shift
checks=("PR title (conventional commits)" "actionlint" "$@")
warn() { echo "warning: $*" >&2; }

echo "==> Settings: $repo"
gh api -X PATCH "repos/$repo" --silent \
  -F has_wiki=false -F has_projects=false -F has_discussions=false \
  -F allow_squash_merge=true -F allow_merge_commit=false -F allow_rebase_merge=false \
  -f squash_merge_commit_title=PR_TITLE -f squash_merge_commit_message=BLANK \
  -F delete_branch_on_merge=true -F allow_auto_merge=true -F allow_update_branch=true

echo "==> Labels (release-note categories in .github/release.yml)"
while IFS=: read -r name color description; do
  gh label create "$name" -R "$repo" --color "$color" --description "$description" --force
done <<'LABELS'
breaking:b60205:Breaking change, listed first in release notes
enhancement:a2eeef:New feature or request
bug:d73a4a:Something isn't working
security:ee0701:Security fix or hardening
documentation:0075ca:Improvements or additions to documentation
ci:ededed:CI, build or tooling
testing:c5def5:Tests
dependencies:0366d6:Dependency update
skip-changelog:cccccc:Leave out of release notes
LABELS

echo "==> Security"
gh api -X PUT "repos/$repo/vulnerability-alerts" --silent || warn "Dependabot alerts not enabled"
gh api -X PUT "repos/$repo/automated-security-fixes" --silent || warn "Dependabot security updates not enabled"
gh api -X PUT "repos/$repo/private-vulnerability-reporting" --silent ||
  warn "private vulnerability reporting not enabled (public repos only)"
echo '{"security_and_analysis":{"secret_scanning":{"status":"enabled"},"secret_scanning_push_protection":{"status":"enabled"}}}' |
  gh api -X PATCH "repos/$repo" --silent --input - ||
  warn "secret scanning not enabled (needs a public repo or GitHub Advanced Security)"

id=$(gh api "repos/$repo/rulesets" --jq '.[] | select(.name == "main branch protection" and .source_type == "Repository") | .id' 2>/dev/null || true)
if [ -n "$id" ]; then
  while IFS= read -r check; do
    [ -n "$check" ] && checks+=("$check")
  done < <(gh api "repos/$repo/rulesets/$id" --jq '.rules[] | select(.type == "required_status_checks") | .parameters.required_status_checks[].context')
fi
echo "==> Ruleset: main branch protection (requires: ${checks[*]})"
ruleset=$(jq -n '{
  name: "main branch protection", target: "branch", enforcement: "active",
  conditions: {ref_name: {include: ["~DEFAULT_BRANCH"], exclude: []}},
  bypass_actors: [{actor_id: 5, actor_type: "RepositoryRole", bypass_mode: "always"}],
  rules: [
    {type: "required_linear_history"}, {type: "non_fast_forward"}, {type: "deletion"},
    {type: "required_status_checks", parameters: {
      strict_required_status_checks_policy: true, do_not_enforce_on_create: false,
      required_status_checks: [$ARGS.positional | unique[] | {context: ., integration_id: 15368}]}},
    {type: "pull_request", parameters: {
      allowed_merge_methods: ["squash"], dismiss_stale_reviews_on_push: false,
      require_code_owner_review: false, require_last_push_approval: false,
      required_approving_review_count: 0, required_review_thread_resolution: false}}
  ]}' --args "${checks[@]}")
if [ -n "$id" ]; then
  gh api -X PUT "repos/$repo/rulesets/$id" --silent --input - <<<"$ruleset"
else
  gh api -X POST "repos/$repo/rulesets" --silent --input - <<<"$ruleset"
fi || warn "ruleset not applied (private repos need GitHub Pro or Team)"

# CodeQL default setup only accepts languages GitHub has detected on the
# default branch.
echo "==> CodeQL for workflow files"
gh api -X PATCH "repos/$repo/code-scanning/default-setup" --silent \
  -f state=configured -f 'languages[]=actions' ||
  warn "CodeQL not enabled (needs workflows on the default branch, and a public repo on GitHub Free)"

echo "Done: https://github.com/$repo/settings"
