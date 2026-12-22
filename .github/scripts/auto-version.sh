#!/usr/bin/env bash
# Raise the patch version on main after a merge that changed the app.
#
# Runs once the tests pass on main. It waits for the merge's own deploy, so
# that the version commit deploys after it and is the one left running.
# Needs GITHUB_REPOSITORY, GITHUB_SHA and GH_TOKEN.
set -euo pipefail

POLL_SECONDS="${POLL_SECONDS:-15}"
POLL_LIMIT="${POLL_LIMIT:-80}"

# What the image ships. Docs and tests alone do not make a new version.
APP_PATHS=(main.py src static config assets Dockerfile pyproject.toml uv.lock)

# A pull request may set the version itself. Comparing with the last version
# change also covers a merge whose own run did not get this far.
last_bump=$(git log --first-parent --diff-merges=first-parent \
    -G'^version = ' -1 --no-patch --format=%H -- pyproject.toml)
if git diff --quiet "$last_bump" HEAD -- "${APP_PATHS[@]}"; then
    echo "The app has not changed since its version did; nothing to do."
    exit 0
fi

deploy=pending
for ((attempt = 0; attempt < POLL_LIMIT; attempt++)); do
    deploy=$(gh api "repos/$GITHUB_REPOSITORY/commits/$GITHUB_SHA/check-runs?per_page=100" \
        --jq '[.check_runs[] | select(.app.slug == "google-cloud-build")][0]
              | .conclusion // "pending"') || deploy=pending
    [ "$deploy" = pending ] || break
    sleep "$POLL_SECONDS"
done
if [ "$deploy" != success ]; then
    echo "::error::The deploy of $GITHUB_SHA is '$deploy', so the version was not raised."
    exit 1
fi

git fetch --quiet origin main
if [ "$(git rev-parse FETCH_HEAD)" != "$GITHUB_SHA" ]; then
    echo "main has moved on; the run for its newest merge raises the version."
    exit 0
fi

uv version --bump patch --no-sync
version=$(uv version --short)
git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
git commit --quiet -m "Bump the version to $version" -- pyproject.toml uv.lock
# Refused, never forced, if a merge lands at this moment; that merge's run
# then raises the version.
git push origin HEAD:main
echo "Version $version is on main and deploys next."
