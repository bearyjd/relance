#!/usr/bin/env bash
# Apply the repository settings and protect main. Safe to run again.
# Run it once the workflows are on main; before that the required checks never report.
set -euo pipefail
repo="${1:-bearyjd/relance}"

gh api -X PATCH "repos/$repo" \
  -F allow_auto_merge=true -F allow_squash_merge=true \
  -F allow_merge_commit=false -F allow_rebase_merge=false \
  -F delete_branch_on_merge=true >/dev/null

# app_id 15368 is GitHub Actions: a status posted by anything else does not count.
checks=""
for check in lint test invariants container gitleaks pip-audit sast trivy no-real-data guard eval; do
  checks+="${checks:+,}{\"context\":\"$check\",\"app_id\":15368}"
done

gh api -X PUT "repos/$repo/branches/main/protection" --input - >/dev/null <<JSON
{
  "required_status_checks": {"strict": true, "checks": [$checks]},
  "enforce_admins": true,
  "required_pull_request_reviews": {"required_approving_review_count": 0},
  "restrictions": null,
  "required_linear_history": true,
  "allow_force_pushes": false,
  "allow_deletions": false
}
JSON

gh api -X PUT "repos/$repo/actions/permissions/workflow" \
  -f default_workflow_permissions=read -F can_approve_pull_request_reviews=false >/dev/null
gh api -X PUT "repos/$repo/vulnerability-alerts" >/dev/null
gh api -X PUT "repos/$repo/private-vulnerability-reporting" >/dev/null
# Publishing a release waits for the owner's click.
owner_id="$(gh api "repos/$repo" --jq .owner.id)"
gh api -X PUT "repos/$repo/environments/release" --input - >/dev/null <<JSON
{"reviewers": [{"type": "User", "id": $owner_id}]}
JSON
gh api -X PATCH "repos/$repo" --input - >/dev/null <<'JSON'
{"security_and_analysis": {
  "secret_scanning": {"status": "enabled"},
  "secret_scanning_push_protection": {"status": "enabled"}
}}
JSON
echo "main is protected on $repo"
