# npm audit exceptions

CI fails on any high or critical finding in a production dependency
(`npm audit --omit=dev --audit-level=high`). A finding that can't be fixed yet is listed here
with the date, the advisory, why it can't be fixed and when it will be checked again. Nothing is
silenced in `package.json` or the audit command.

| Date | Package | Advisory | Why it can't be fixed yet | Check again |
|---|---|---|---|---|

None as of 24 Dec 2026: `npm audit --omit=dev` reports 0 vulnerabilities.
