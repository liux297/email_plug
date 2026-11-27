#!/bin/bash
# Automatically pull, merge, commit and push changes.
# Usage: ./auto_push.sh [commit message]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

BRANCH="$(git rev-parse --abbrev-ref HEAD)"
MESSAGE="${1:-chore: auto sync changes}"

if [ -z "$(git status --porcelain)" ]; then
    echo "No local changes to push."
    exit 0
fi

echo "Staging local changes..."
git add -A

echo "Committing local changes..."
git commit -m "$MESSAGE"

echo "Pulling latest changes from origin/$BRANCH..."
if ! git pull --no-edit origin "$BRANCH"; then
    if git diff --name-only --diff-filter=U | grep -q .; then
        echo "Merge conflicts detected. Attempting automatic resolution..."
        git diff --name-only --diff-filter=U | while IFS= read -r file; do
            if git checkout --ours -- "$file" 2>/dev/null; then
                git add -- "$file"
                echo "Resolved conflict in $file (kept local version)."
            else
                echo "Cannot automatically resolve conflict in $file."
                exit 2
            fi
        done
        git commit --no-edit
    else
        echo "Pull failed without merge conflicts. Please review manually."
        exit 1
    fi
fi

echo "Pushing to origin/$BRANCH..."
git push origin "$BRANCH"
echo "Done."
