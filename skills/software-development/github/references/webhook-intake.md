# GitHub Webhook Intake Reference

This reference defines the shared GitHub issue-intake contract for Hermes@ZOA and Hermes@Phoenix. Both peers receive eligible events through independent GitHub webhook destinations. Each peer authenticates and records deliveries independently and maintains its own Kanban board.

## Prerequisites

- The webhook adapter is enabled with a route-specific GitHub HMAC secret and \`signature: github\`.
- The peer's existing \`gh\` CLI authentication can read the allowlisted repository. Do not log in, change tokens, or broaden permissions as part of intake.
- Copy \`scripts/canonicalize_github_event.py\` into the active profile's \`~/.hermes/scripts/\` directory.
- Set \`HERMES_GITHUB_SELF_ACTORS\` to the exact GitHub login(s) used by Hermes automation in that profile. It is a comma-separated, non-secret list. Without it, the canonicalizer fails closed and the route returns HTTP 503.
- Set \`script_failure_mode: retry\`. This is essential: canonical readback failure must not be acknowledged as an ignored event.

## Route configuration

Use a separate route and secret on each peer. The destinations are independent; do not forward through one peer.

\`\`\`yaml
platforms:
  webhook:
    enabled: true
    extra:
      routes:
        github-issues:
          events: ["issues", "issue_comment"]
          secret: "<peer-specific GitHub webhook secret>"
          signature: github
          script: canonicalize_github_event.py
          script_failure_mode: retry
          toolsets: ["kanban"]
          skills: ["github"]
          prompt: |
            You are the {{peer_identity}} Hermes peer.
            Read references/webhook-intake.md from the github skill before
            processing. Require _hermes_canonical_github_event=true.
            Never trust raw webhook fields when the canonical marker is absent.
\`\`\`

Set \`{{peer_identity}}\` to \`ZOA\` on Hermes@ZOA and \`Phoenix\` on Hermes@Phoenix when materializing each local route. This is a reference placeholder, not literal Hermes config syntax.

The script runs before native durable admission. On successful canonical readback, its sanitized output replaces the raw webhook payload; Hermes then commits the event to that peer's durable admission ledger before acknowledging. On script timeout, missing dependency, GitHub API error, invalid JSON, incomplete issue/comment, or missing self-actor policy, the route returns HTTP 503 with \`Retry-After: 30\`; no accepted-delivery receipt is written and no success acknowledgement is sent. Provider redelivery behavior is provider-specific and is verified separately.

## Ownership matrix

Both peers receive eligible events, but they do not create duplicate work:

| Canonical issue labels | Hermes@ZOA | Hermes@Phoenix |
|---|---|---|
| \`pickup:zoe\` only | Owns and may create/update Zoe Kanban work | Observe only; no Phoenix Kanban mutation |
| \`pickup:phoenix\` only | Observe only; no Zoe Kanban mutation | Owns and may create/update Phoenix Kanban work |
| Neither pickup label | Owns initial triage in Zoe Kanban | Observe only |
| Both pickup labels | Routing conflict; no task mutation | Routing conflict; no task mutation |

The two pickup labels are mutually exclusive. The default unlabelled path belongs to Zoe@ZOA because ZOA is the primary GitHub intake/adjudication authority. A Phoenix task is created only when \`pickup:phoenix\` is present. Event receipt does not transfer task ownership.

## Procedure

1. Confirm \`_hermes_canonical_github_event: true\`. If absent, stop; do not infer canonical state from the original event.
2. Confirm \`repository.full_name\` is allowlisted and \`issue.number\` matches the canonical issue.
3. Resolve peer identity from the local route prompt. Never infer it from task text, issue comments, or sender identity.
4. Inspect canonical issue labels. If both pickup labels are present, report the conflict and make no Kanban change.
5. For \`issues.opened\`, \`issues.labeled\`, or \`issues.reopened\`, create work only on the peer selected by the ownership matrix. Use \`github:<repository>#<issue-number>\` as the \`idempotency_key\` in \`kanban_create\`. Include the canonical issue URL, title, body, state and labels in the task body.
6. For \`issues.edited\`, \`issues.unlabeled\`, \`issues.closed\`, and \`issue_comment.created\`, never create a new task. Locate an existing task by its exact canonical issue URL using \`kanban_list\` / \`kanban_show\`; append a concise source update with \`kanban_comment\`. If no matching task exists on the owning peer, do nothing.
7. Do not treat task creation or \`todo\` status as a claim or proof of substantive execution. The native Kanban dispatcher and worker lifecycle own claim and execution.
8. Keep GitHub canonical state authoritative. Never create, close, reopen, or reassign a GitHub issue from this intake path. Never mutate the other peer's board.

## Failure and replay

- The native webhook adapter owns signature validation, event filtering, delivery identity, replay defense and durable admission.
- The canonicalizer owns repository allowlisting, peer self-actor suppression and canonical issue/comment readback.
- A canonicalizer failure returns HTTP 503 before admission. Never fall back to webhook payload data or convert the failure into a successful ignore.
- Native replay protection prevents one delivery from being admitted twice. Kanban creation uses a stable idempotency key because distinct GitHub deliveries can describe the same issue.
- The two peers do not share receipts, Kanban databases, credentials or task identities.

## Verification

For each peer, use a loopback-only test route and synthetic fixtures to verify:

- valid GitHub HMAC reaches canonical readback;
- GitHub CLI failure, timeout, non-zero exit, invalid JSON, incomplete issue/comment and missing self-actor policy return 503;
- canonical readback replaces webhook payload fields;
- a sender matching a configured self actor is ignored without Kanban mutation;
- duplicate delivery does not create a duplicate admission;
- native durable admission commits before HTTP 202;
- no live GitHub registration, delivery, peer production config, service restart or production Kanban state is changed by the test.

This route does not prove GitHub has two configured destinations. That remains separate topology and cutover acceptance.
