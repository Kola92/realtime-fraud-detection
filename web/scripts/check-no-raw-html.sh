#!/usr/bin/env bash
# Fails if web/src writes raw HTML or bypasses Angular's sanitizer, from a template or from
# TypeScript (step 8b review, change 4; widened in the 8b-2 review). Event fields come from
# the API, and Angular's escaping is the only guarantee.
set -u
cd "$(dirname "$0")/.."
pattern='innerHTML|outerHTML|insertAdjacentHTML|bypassSecurityTrust|document\.write'
if grep -rnE "$pattern" src; then
  echo "web/src must not use innerHTML, outerHTML, insertAdjacentHTML, bypassSecurityTrust or document.write"
  exit 1
fi
echo "no raw HTML in web/src"
