#!/usr/bin/env sh
# Rebuilds the dashboard and fails if Frontend/dist differs from the committed copy.
# Databricks serves the committed dist/, so a source change without a rebuild never ships.
# Usage (from anywhere): sh Frontend/scripts/check-dist.sh
set -eu
cd "$(dirname "$0")/.."

npm ci --no-audit --no-fund
npm run build

changes=$(git status --porcelain -- dist)
if [ -n "$changes" ]; then
  echo "Frontend/dist is out of date with Frontend/src:" >&2
  echo "$changes" >&2
  echo "Run 'npm run build' in Frontend/ and commit dist/." >&2
  exit 1
fi
echo "Frontend/dist matches the source."
