---
name: seoyeon-ops
description: Operate, test and diagnose the Seo-yeon Bluesky runtime, encrypted state, provider billing and delivery recovery.
---

# Seo-yeon operations

Read README and docs/OPERATIONS.md for current commands. Use `python scripts/run_tests.py`: it creates a disposable checkout, removes credentials and blocks network access.

Before pushing code, run the isolated suite, `python agent_runner.py --status`, and `python agent_runner.py --dry-run`. Offline status deliberately hides credentials and does not fetch live weather. Verify these commands leave production data unchanged. Do not require a particular action, draft or test count.

`--auto`, `--check-master`, `--daily-summary`, `--ask-master` and `--consolidate` are live operational commands. Do not run them merely as tests. `--preview` can incur real provider charges despite blocking publication and isolating state; it does not debit the production ledger.

For uncertainty, inspect `python scripts/maintain.py pending`. Verify provider receipts before reconciliation. Never automatically resend a timed-out DM or Telegram message. Never discard submitted cost reservations because time passed; submitted Kie.ai image holds with a `taskId` auto-reconcile on live wakeup only against verified `recordInfo` receipts, never by elapsed time. Failed vault decryption blocks saving; preserve ciphertext and keys.

Do not print private messages, decrypted files or tokens. Production checkpoint configuration requires explicit operational authorization. Preserve the latest remote state when integrating source changes.

The operator is addressed as "my master" or "my human". This skill does not authorize messaging, publishing, spending or production changes outside the user's scope.

Read `docs/DISCUSSION.md` for focused knowledge contribution. Preserve source/quote validation and review before social publication; missing evidence permits only grounded interpretation, ordinary conversation or silence. No reply quotas, canned lessons, fabricated expertise or consequential personalized advice. Research must not send private messages to websites; model review is probabilistic and requires editorial evaluation.

When diagnosing inactivity, distinguish missing wakeups from chosen silence, model choice unavailability (`model_unavailable`, which skips `reflect()` and triggers a deduplicated operational alert after 3 consecutive live ticks), invalid model choice (`invalid_choice`), draft/review rejection, and delivered or explicitly abandoned social operations removed before selection. Abandonment must not become a successful receipt or an automatic retry. A recovered receipt is not evidence of a new like. Failed image blob uploads or pixel reviews fail closed without text-post fallback. Interaction learning logs contain status only; a valid empty update must remain permissible. External scheduler cutover requires a successful offline workflow dispatch and verified activation before removing the existing schedule; keep one periodic dispatcher.

Telegram behavior is documented in `docs/TELEGRAM.md`. Keep operator conversation scoped and encrypted; casual keywords must not authorize publication. Preserve frozen reply/command stages, receipt-based success, and explicit interrupted-command resolution. Personal check-in preferences must not disable operational alerts. No scripted devotion or automatic emotional recharge. Classifier and acknowledgment share runtime capabilities. Preserve validated selfie/POV intent through scene generation and do not replay historical operator requests to test improvements.

Checkpoint push failures use bounded retry and exact remote-commit verification. Check the categorized diagnostic; do not bypass persistence or force push to make a run green. Final workflow persistence must attempt already-created commits even with a clean index. Remote divergence requires state review, never blind encrypted-vault replacement.

For stale social targets, inspect recency_exclusions. New public interactions require a target authored within 72 hours; indexing/repost time is not freshness. A fresh answer in an older thread remains eligible. Preserve fail-closed handling for absent or invalid dates and the separate durable delivery recovery path.

For persistent silence, inspect original_idea_status and choice_rejection before changing cadence or thresholds. The optional original-idea call is billed through normal reservations; unavailable ideas must not compel posting. Instruction-override attempts use unified Unicode-normalized screening across public notifications, feed filters, stranger DMs (`grounded_draft(..., private=True, untrusted=True)`), and `learn_interaction(..., scope != "operator")` while preserving raw evidence and never triggering auto-likes or follows.

Public web reading uses agent/reading.py with at most two observed allowlisted links; source_url must remain exact into drafting. Preserve offline fetch isolation, correction quarantine and the distinction between partial excerpts and unread reference leads. Custom feed discovery (`BSKY_CUSTOM_FEEDS` / saved feeds / `ENABLE_CUSTOM_FEED_DISCOVERY`), new-follower inspection, and `@mention` DID resolution (`build_facets`) must skip network lookups in offline mode (and explicit-`topics` discovery calls stay scoped to timeline + search). Bounded multi-action sessions (`MAX_ACTIONS_PER_TICK`) require an independent `bsky_client.action_identity` plus fresh daily-cap and recency verification before executing a companion action, and transient direct-reply failures keep `notification_attempts` retryable once unless `chosen_silence` or a second failure retires them.
