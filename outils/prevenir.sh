#!/usr/bin/env bash
# Transforme alerte.md en message GitHub (le propriétaire reçoit un e-mail). Un seul message ouvert à la fois ;
# il est refermé tout seul dès que le robot refonctionne.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 0
ouvert=$(gh issue list --repo "$GITHUB_REPOSITORY" --state open --search '"Robot :" in:title author:app/github-actions' --json number --jq '.[0].number // empty' 2>/dev/null || true)
if [ -s alerte.md ]; then
  if [ -z "$ouvert" ]; then
    titre=$(head -n 1 alerte.md)
    tail -n +2 alerte.md > alerte-texte.md
    gh issue create --repo "$GITHUB_REPOSITORY" --title "Robot : $titre" --body-file alerte-texte.md --assignee "$GITHUB_REPOSITORY_OWNER" \
      || gh issue create --repo "$GITHUB_REPOSITORY" --title "Robot : $titre" --body-file alerte-texte.md
  fi
elif [ -n "$ouvert" ] && [ "${PASSAGE_REUSSI:-non}" = "oui" ]; then
  gh issue close "$ouvert" --repo "$GITHUB_REPOSITORY" --comment "Le robot refonctionne."
fi
exit 0
