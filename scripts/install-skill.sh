#!/usr/bin/env bash
# Install the nomis-extract skill for Claude Code.
#
#   bash scripts/install-skill.sh            # symlink into ~/.claude/skills (default)
#   bash scripts/install-skill.sh --copy     # copy instead, if you prefer a snapshot
#   bash scripts/install-skill.sh --project /path/to/repo   # install into one project only
#
# A symlink means a `git pull` here updates the skill in place.
set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
src="$repo/skills/nomis-extract"
mode="link"
dest_root="$HOME/.claude/skills"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --copy) mode="copy"; shift ;;
    --project) dest_root="$(cd "$2" && pwd)/.claude/skills"; shift 2 ;;
    -h|--help) sed -n '2,9p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 1 ;;
  esac
done

mkdir -p "$dest_root"
dest="$dest_root/nomis-extract"

if [[ -e "$dest" || -L "$dest" ]]; then
  echo "Replacing existing $dest"
  rm -rf "$dest"
fi

if [[ "$mode" == "link" ]]; then
  ln -s "$src" "$dest"
else
  cp -r "$src" "$dest"
fi
echo "Installed skill: $dest ($mode)"

# Merge the trigger entry into skill-rules.json, preserving any other skills.
rules_src="$repo/skills/skill-rules.json"
rules_dest="$dest_root/skill-rules.json"

if ! command -v jq >/dev/null 2>&1; then
  echo "jq not found - merge the 'nomis-extract' key from $rules_src into $rules_dest by hand." >&2
  exit 0
fi

if [[ -f "$rules_dest" ]]; then
  cp "$rules_dest" "$rules_dest.bak"
  jq -s '.[0] * {"nomis-extract": .[1]["nomis-extract"]}' "$rules_dest" "$rules_src" > "$rules_dest.tmp"
  mv "$rules_dest.tmp" "$rules_dest"
  echo "Merged trigger rules into $rules_dest (backup at $rules_dest.bak)"
else
  cp "$rules_src" "$rules_dest"
  echo "Wrote $rules_dest"
fi
