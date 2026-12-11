# Repository collaboration rules

## Automatic commits

- After completing a user-requested feature, module, optimization, or code upgrade, create a local Git commit by default. Stage only files or hunks related to that task, preserving unrelated work already in the worktree.
- Do not automatically commit changes to subscription, billing, license or entitlement, authentication, identity, credentials, secrets, or access-control modules. If protected and ordinary changes are mixed, commit only the clearly separable ordinary changes; if they cannot be separated safely, leave them uncommitted and explain why.
- A commit does not authorize pushing, publishing, merging, or deploying. Do those only when the user asks.
