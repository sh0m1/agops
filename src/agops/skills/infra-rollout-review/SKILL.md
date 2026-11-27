---
name: infra-rollout-review
description: Review Terraform or GitOps rollouts that span repositories or environments and assess deployment readiness.
metadata:
  managed-by: agops
---

# Infrastructure rollout reviews

Use read-only checks throughout the review.

1. Read the relevant domain and workstream notes for ownership and scope.
   Read the repository instructions for each part of the rollout.
2. Trace the module, the stack or claim that uses it, the release, and the deployment target.
   Verify the version pins and cite the repository and ref for each part of the rollout.
3. Record the expected changes by environment and the order required by dependencies.
   Define measurable canary success criteria and the conditions that trigger rollback.
4. Give a readiness verdict. Support it with file paths, release references, or observed deployment status.
   List the live checks still needed and the environment for each.
