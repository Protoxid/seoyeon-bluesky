"""
agent/runner.py — Master Autonomous Agent Execution Runner.

Executes a single autonomous tick of Seo-yeon:
  1. Gathers sensory inputs (Seoul environment, notifications, DMs, timeline).
  2. Evaluates context with the cognitive decision engine.
  3. Executes the winning action (post, reply, DM, like, or NO_ACTION).
  4. Records interactions into persistent multi-tier memory.
  5. Outputs rich, structured observability logs.

Usage:
  python -m agent.runner --auto
  python -m agent.runner --dry-run
  python -m agent.runner --status
  python -m agent.runner --force-action PUBLISH_TEXT_POST
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import sys
import os
from typing import Any, Dict, List, Optional

# Module execution must establish isolation before persistent singletons are imported.
if __name__ == "__main__":
    from .cli import main as isolated_main
    sys.exit(isolated_main())

# Ensure UTF-8 output on Windows consoles
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from .config import LOGS_DIR, config
from .context_engine import build_environment_context, get_seoul_datetime
from .memory_store import memory_store
from .bsky_client import bsky_client
from .budget_manager import budget_manager
from .decision_engine import ActionType, DecisionOutcome, decision_engine
from .generator import generator
from .image_engine import image_engine
from .narrative_engine import narrative_engine
from .notifier import notifier
from .validator import validator


TICK_LOG_FILE = LOGS_DIR / "tick_history.jsonl"



def _record_life(context, text, uri, kind):
    """Keep her fictional life consistent: what she published about her day becomes continuity."""
    try:
        from .life import journal
        journal().record(context.date_display, text, kind=kind, uri=uri)
    except Exception as exc:  # Continuity is best-effort; delivery already succeeded.
        print(f"[Life] Could not record post in life journal: {type(exc).__name__}")


THREAD_SEPARATOR = "\n---\n"


def _publish_thread(post_text):
    """Publish a post, plus up to two continuation replies when the draft is split with ---.

    Each part gets its own delivery identity so the outbox does not treat a continuation as a
    duplicate of the first post. If the run stops between parts, the first post stands alone.
    """
    parts = [p.strip() for p in post_text.split(THREAD_SEPARATOR) if p.strip()][:3]
    if not parts:
        return {}, []
    first = bsky_client.publish_text_post(parts[0])
    uris = [first.get("uri")] if first.get("uri") else []
    if not uris or len(parts) == 1:
        return first, uris
    base_identity = getattr(bsky_client, "action_identity", "")
    root = parent = first
    try:
        for number, part in enumerate(parts[1:], start=2):
            bsky_client.action_identity = f"{base_identity}:thread{number}"
            reply = bsky_client.publish_reply(part, parent.get("uri", ""), parent.get("cid", ""), root.get("uri", ""), root.get("cid", ""))
            if not reply.get("uri"):
                print(f"  [Thread] Part {number} not confirmed; leaving the thread as is.")
                break
            uris.append(reply["uri"])
            parent = reply
    finally:
        bsky_client.action_identity = base_identity
    return first, uris


def _generate_reviewed_photo(post_text, context, hint, index, total, is_dry, image_kind="unspecified"):
    """Plan, generate and review one photo. Returns (bytes or None, alt_text, status)."""
    photo_hint = hint if total == 1 else f"{hint or ''}\n(photo {index + 1} of {total}: a different angle, object or moment of the same scene)"
    scene_desc = generator.determine_image_scene(post_text, context, hint=photo_hint, image_kind=image_kind)
    scene = getattr(generator, "last_scene", {}) or {}
    print(f"  Photo plan {index + 1}/{total}: {'selfie' if scene.get('is_selfie') else 'pov'}, location={scene.get('location')}")
    if not scene_desc:
        return None, "", "image_scene_unavailable"
    from .budget_manager import IMAGE_GEN_COST
    img_res_id = budget_manager.reserve(IMAGE_GEN_COST, action_type="image_generation", provider="kie.ai")
    if not img_res_id:
        return None, "", "image_budget_unavailable"
    image_engine.reservation_id = img_res_id
    budget_manager.mark_submitted(img_res_id)
    try:
        img_bytes, _, _ = image_engine.generate_image(scene_desc, is_selfie=scene.get("is_selfie"),
                                                      location=scene.get("location"), place=scene.get("place"), dry_run=is_dry)
        if not img_bytes:
            if getattr(image_engine, "last_outcome", "uncertain") in {"not_sent", "rejected"}:
                budget_manager.release(img_res_id)
            return None, "", "image_generation_failed"
        budget_manager.reconcile(img_res_id, IMAGE_GEN_COST, action_type="image_generation", details="provider completion; estimated tariff")
        approved, alt_text = generator.review_image(img_bytes, post_text, scene_desc)
        return (img_bytes, alt_text, "approved") if approved else (None, "", "image_review_rejected")
    finally:
        image_engine.reservation_id = None

def log_tick(entry: Dict[str, Any]) -> None:
    entry.setdefault("discussion_status", getattr(generator, "last_discussion_status", "not_attempted"))
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    with open(TICK_LOG_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _has_consecutive_model_unavailable(min_streak: int = 3) -> bool:
    if not TICK_LOG_FILE.exists():
        return False
    try:
        selections = []
        for line in TICK_LOG_FILE.read_text(encoding="utf-8").splitlines()[-40:]:
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("event") == "discussion_selection" and not row.get("dry_run"):
                selections.append((row.get("diagnostics") or {}).get("selection"))
        return len(selections) >= min_streak and all(s == "model_unavailable" for s in selections[-min_streak:])
    except Exception:
        return False


def print_header(title: str) -> None:
    print("\n" + "=" * 65)
    print(f"  {title}")
    print("=" * 65)


# Sentinel returned by an action executor when it has already logged the tick and the run must end with exit code 0.
_EARLY_EXIT = object()


def _log_abort(context, is_dry, reason, result_details):
    """Log a NO_ACTION tick for a safety/restraint abort."""
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    log_tick({
        "ts": now_iso,
        "seoul_time": context.seoul_time_display,
        "action": "NO_ACTION",
        "reason": reason,
        "dry_run": is_dry,
        "executed": True,
        "details": result_details,
        "budget": budget_manager.get_summary(),
    })


def _log_draft_unavailable(is_dry, status="draft_unavailable"):
    log_tick({"ts": dt.datetime.now(dt.timezone.utc).isoformat(), "action": "NO_ACTION", "executed": False, "status": status, "dry_run": is_dry})


def _execute_no_action(outcome, context, is_dry):
    selection_status = (getattr(outcome, "discussion_diagnostics", None) or {}).get("selection")
    if selection_status == "model_unavailable":
        print("\n[Outcome] Decision is NO_ACTION (model choice unavailable).")
        if not is_dry and _has_consecutive_model_unavailable(3):
            notifier.operational_alert("model_unavailable", dry_run=is_dry)
    else:
        print("\n[Outcome] Decision is NO_ACTION. Seo-yeon remains quietly offline. Restraint preserved.")
    if not is_dry and selection_status != "model_unavailable":
        from .continuity import reflect
        reflect(context)
        try:
            # Every few days she reviews how her posts went and may adjust her own habits (bounded).
            from .self_model import self_model
            self_model().maybe_review(context)
        except Exception as exc:
            print(f"[SelfModel] Review skipped: {type(exc).__name__}")
    return True, {"action": "NO_ACTION", "reason": outcome.reason}


def _execute_text_post(outcome, context, is_dry):
    executed = False
    result_details: Dict[str, Any] = {}
    print("\n[Generating Original Text Post...]")
    post_text, model_used = generator.generate_post(outcome.intent, context, topic_hint=outcome.target_data.get("topic_hint"),
                                                    post_kind=outcome.target_data.get("post_kind", "thought"),
                                                    allow_thread=bool(outcome.target_data.get("thread")))
    print(f"  Draft ({model_used}): \"{post_text}\"")

    if not post_text:
        _log_draft_unavailable(is_dry)
        return _EARLY_EXIT
    res, part_uris = _publish_thread(post_text)
    if res.get("uri"):
        print(f"  [SUCCESS] Published: {res.get('uri')}" + (f" (+{len(part_uris) - 1} thread replies)" if len(part_uris) > 1 else ""))
        if not is_dry:
            memory_store.record_recent_post(post_text, topic="general_thought", post_id=res.get("uri", ""))
            memory_store.log_episode("post", "Published spontaneous thought", {"text": post_text, "uri": res.get("uri")})
            from .continuity import learn_interaction
            learn_interaction(res["uri"], "", post_text, "self")
            _record_life(context, post_text, res["uri"], "post")
        executed = True
        result_details = {"uri": res.get("uri"), "text": post_text, "model": model_used, "thread_parts": len(part_uris)}
    return executed, result_details


def _execute_image_post(outcome, context, is_dry):
    executed = False
    result_details: Dict[str, Any] = {}
    # The proposal step decides selfie vs first-person shot; anything else keeps the scene planner's choice.
    image_kind = "selfie" if outcome.target_data.get("image_kind") == "selfie" else "unspecified"
    post_text, model_used = generator.generate_post(outcome.intent, context, topic_hint=outcome.target_data.get("topic_hint"), include_image=True,
                                                    post_kind=outcome.target_data.get("post_kind", "moment"), image_kind=image_kind)
    print(f"  Caption Draft ({model_used}, {getattr(generator, 'last_discussion_status', '')}): \"{post_text}\"")
    if not post_text:
        _log_draft_unavailable(is_dry)
        return _EARLY_EXIT
    # Occasionally a small photo dump; each extra photo needs its own image budget.
    try:
        wanted = max(1, min(int(outcome.target_data.get("photos") or 1), 3))
    except (TypeError, ValueError):
        wanted = 1
    photos, statuses = [], []
    first_is_selfie = False
    for index in range(wanted):
        if index and not budget_manager.can_generate_image()[0]:
            break
        img_bytes, alt_text, status = _generate_reviewed_photo(post_text, context, outcome.target_data.get("topic_hint"),
                                                               index, wanted, is_dry, image_kind=image_kind if index == 0 else "unspecified")
        statuses.append(status)
        if img_bytes:
            if index == 0:
                first_is_selfie = bool((getattr(generator, "last_scene", {}) or {}).get("is_selfie"))
            photos.append((img_bytes, alt_text))
        elif index == 0 and status == "image_scene_unavailable":
            _log_draft_unavailable(is_dry, status)
            return _EARLY_EXIT  # No justified scene, no fabricated fallback.
    if not photos:
        result_details = {"status": statuses[0] if statuses else "image_generation_failed", "request_id": getattr(image_engine, "last_task_id", "")}
    else:
        if len(photos) == 1:
            res = bsky_client.publish_image_post(post_text, photos[0][0], alt_text=photos[0][1])
        else:
            res = bsky_client.publish_image_post(post_text, [b for b, _ in photos], alt_text=[a for _, a in photos])
        executed = bool(res.get("uri"))
        if executed and not is_dry:
            memory_store.record_recent_post(post_text, topic="image_post", post_id=res["uri"], has_image=True, is_selfie=first_is_selfie)
            from .continuity import learn_interaction
            learn_interaction(res["uri"], "", post_text, "self")
            _record_life(context, post_text, res["uri"], "selfie" if first_is_selfie else "photo")
        result_details = {"uri": res.get("uri"), "text": post_text, "alt_text": [a for _, a in photos],
                          "photos": len(photos), "photo_statuses": statuses,
                          "status": "delivered" if executed else "delivery_uncertain"}
    return executed, result_details


def _execute_reply_comment(outcome, context, is_dry, auth_ok):
    executed = False
    result_details: Dict[str, Any] = {}
    notif = outcome.target_data.get("notification", {})
    target_author = notif.get("author", {}).get("handle", "user")
    target_uri = notif.get("uri", "")
    target_cid = notif.get("cid", "")
    user_text = outcome.target_data.get("text", "")
    profile = outcome.target_data.get("profile") or memory_store.get_user_profile(target_author)

    print(f"\n[Processing Inbound Mention/Comment from @{target_author}...]")
    print(f"  User said: \"{user_text}\"")

    # 1. Pre-execution Safety: Check memory store
    if memory_store.has_replied_to_notification(target_uri) or memory_store.has_replied_to_post(target_uri):
        print(f"  [SAFETY ABORT] Target {target_uri} already marked as replied in memory. Preventing duplicate comment.")
        memory_store.mark_notification_handled(notif.get("uri", ""), target_post_uri=target_uri)
        if auth_ok:
            bsky_client.update_seen()
        result_details = {"status": "aborted_duplicate_comment", "target_uri": target_uri}
        _log_abort(context, is_dry, f"Safety abort: already replied to {target_author}'s comment ({target_uri}).", result_details)
        return _EARLY_EXIT

    # 2. Pre-execution Safety: Inspect live thread context
    thread_ctx = bsky_client.get_thread_context(target_uri)
    can_reply, block_reason = bsky_client.can_reply_to_thread(target_uri, thread_ctx)
    if not can_reply:
        print(f"  [SAFETY ABORT] {block_reason}. Preventing duplicate comment on same post.")
        memory_store.mark_notification_handled(notif.get("uri", ""), target_post_uri=target_uri)
        if auth_ok:
            bsky_client.update_seen()
        result_details = {"status": "aborted_thread_safety", "reason": block_reason, "target_uri": target_uri}
        _log_abort(context, is_dry, f"Safety abort: {block_reason}.", result_details)
        return _EARLY_EXIT

    # 3. Draft in-character reply
    reply_text, model_used = generator.generate_reply(
        target_author,
        user_text,
        thread_ctx,
        profile,
        context,
        intent=outcome.intent or "friendly_reply",
    )
    print(f"  Draft Reply ({model_used}): \"{reply_text}\"")

    if not reply_text or model_used in ("failed", "fallback"):
        print(f"  [RESTRAINT ABORT] Could not formulate authentic contextual reply. Remaining silent.")
        status = getattr(generator, "last_discussion_status", "")
        should_retire = (status == "chosen_silence") or (
            not is_dry and bool(target_uri) and memory_store.record_notification_attempt(target_uri) >= 2
        )
        if should_retire:
            memory_store.mark_notification_handled(notif.get("uri", ""), target_post_uri=target_uri)
            if auth_ok:
                bsky_client.update_seen()
        result_details = {"status": "aborted_generation_failed", "discussion_status": status, "retired": should_retire, "target_uri": target_uri}
        _log_abort(context, is_dry, f"Restraint abort: could not formulate authentic contextual reply to {target_author}.", result_details)
        return _EARLY_EXIT

    # Resolve root & parent
    record = notif.get("record", {})
    reply_meta = record.get("reply", {})
    root_uri = reply_meta.get("root", {}).get("uri", target_uri) if reply_meta else target_uri
    root_cid = reply_meta.get("root", {}).get("cid", target_cid) if reply_meta else target_cid

    res = bsky_client.publish_reply(reply_text, target_uri, target_cid, root_uri, root_cid)
    if res.get("uri"):
        print(f"  [SUCCESS] Published Reply: {res.get('uri')}")
        if not is_dry:
            memory_store.clear_notification_attempt(target_uri)
        # Optionally like user's comment unless the chooser set like_target=False or the post is an instruction override
        from .validator import ContentValidator
        is_override = bool(outcome.target_data.get("instruction_override_attempt")) or ContentValidator.detect_prompt_injection(user_text)[0]
        if config.allow_likes and not is_dry and not is_override and outcome.target_data.get("like_target", True) is not False:
            like_res = bsky_client.like_post(target_uri, target_cid)
            if isinstance(like_res, dict) and like_res.get("uri"):
                memory_store.record_recent_like(target_uri, target_author)

        if not is_dry:
            memory_store.record_user_interaction(target_author, user_text, reply_text, "reply", did=notif.get("author", {}).get("did", ""))
            memory_store.record_recent_reply(
                target_handle=target_author,
                user_text=user_text,
                reply_text=reply_text,
                uri=res.get("uri", ""),
                target_uri=target_uri,
                root_uri=root_uri,
                notification_uri=notif.get("uri", "")
            )
            from .continuity import learn_interaction
            learn_interaction(res["uri"], user_text, reply_text, profile.did or target_author)
            narrative_engine.detect_and_manage_loops(
                partner_identifier=notif.get("author", {}).get("did", target_author),
                partner_handle=target_author,
                inbound_text=user_text,
                reply_text=reply_text,
                dry_run=is_dry,
            )
        executed = True
        result_details = {"reply_uri": res.get("uri"), "reply_text": reply_text}

    if auth_ok:
        bsky_client.update_seen()
    return executed, result_details


def _execute_dm(outcome, context, is_dry):
    from .vault import vault
    executed = False
    result_details: Dict[str, Any] = {}
    convo_id = outcome.target_data.get("convo_id", "")
    handle = outcome.target_data.get("handle", "user")
    profile = outcome.target_data.get("profile") or memory_store.get_user_profile(handle)
    last_msg_id = outcome.target_data.get("last_message_id", "")

    print("\n[Processing Direct Message Thread...]")  # no counterpart identifiers: Actions logs are public

    # 1. Pre-execution Safety: Verify message not already handled in memory
    if last_msg_id and memory_store.has_replied_to_dm(last_msg_id):
        print(f"  [SAFETY ABORT] Direct message {last_msg_id} already marked handled in memory. Preventing duplicate reply.")
        result_details = {"status": "aborted_duplicate_dm", "last_message_id": last_msg_id}
        _log_abort(context, is_dry, f"Safety abort: already replied to @{handle}'s message ({last_msg_id}).", result_details)
        return _EARLY_EXIT

    raw_msgs = bsky_client.get_convo_messages(convo_id, limit=10) if convo_id else []

    # 2. Pre-execution Safety: Verify last message was not sent by Seo-yeon
    if raw_msgs:
        newest = raw_msgs[-1] if isinstance(raw_msgs, list) else {}
        newest_sender_did = newest.get("sender", {}).get("did", "")
        if bsky_client.did and newest_sender_did == bsky_client.did:
            print(f"  [SAFETY ABORT] Most recent message in convo {convo_id} was already sent by Seo-yeon. Preventing double response.")
            if last_msg_id and not is_dry:
                memory_store.mark_dm_handled(last_msg_id)
            result_details = {"status": "aborted_already_sent_by_self", "convo_id": convo_id}
            _log_abort(context, is_dry, f"Safety abort: already sent last message in conversation with @{handle}.", result_details)
            return _EARLY_EXIT

    dm_history = []
    for m in raw_msgs:
        dm_history.append({
            "sender_handle": handle if m.get("sender", {}).get("did") != bsky_client.did else config.bsky_handle,
            "text": m.get("text", "")
        })

    reply_text, model_used = generator.generate_dm_reply(dm_history, profile, context)
    print(f"  Draft DM ({model_used}): [private message generated: {len(reply_text)} chars]")

    if not reply_text or model_used in ("failed", "fallback", "budget_exceeded"):
        print(f"  [RESTRAINT ABORT] Could not formulate authentic DM response. Remaining silent.")
        result_details = {"status": "aborted_generation_failed", "convo_id": convo_id}
        _log_abort(context, is_dry, f"Restraint abort: could not formulate authentic DM response to @{handle}.", result_details)
        return _EARLY_EXIT

    res = bsky_client.send_dm(convo_id, reply_text)
    is_delivered = False
    if res and (res.get("id") or res.get("simulated")):
        is_delivered = True

    if is_delivered:
        print("  [SUCCESS] Direct Message Sent")
        sent_msg_id = res.get("id") or last_msg_id
        if convo_id and (sent_msg_id or last_msg_id):
            bsky_client.mark_convo_read(convo_id, sent_msg_id or last_msg_id)
        if not is_dry:
            if last_msg_id:
                memory_store.mark_dm_handled(last_msg_id)
            if sent_msg_id:
                memory_store.mark_dm_handled(sent_msg_id)
            memory_store.record_user_interaction(handle, "[private direct message]", "[private direct message reply]", "dm", did=profile.did)
            vault.append_private_dm(convo_id, handle, dm_history[-1]["text"] if dm_history else "", reply_text)
            from .continuity import learn_interaction
            learn_interaction(last_msg_id or sent_msg_id, dm_history[-1]["text"] if dm_history else "", reply_text,
                              profile.did or handle, scope="private:" + (profile.did or handle))
            narrative_engine.detect_and_manage_loops(
                partner_identifier=convo_id or handle,
                partner_handle=handle,
                inbound_text=dm_history[-1]["text"] if dm_history else "",
                reply_text=reply_text,
                dry_run=is_dry,
            )
        executed = True
        result_details = {"dm_sent": True, "to": handle, "char_count": len(reply_text)}
    else:
        print("  [ERROR] DM delivery failed or uncertain. Leaving message unhandled for next tick.")
        executed = False
        result_details = {"dm_sent": False, "to": handle, "error": "delivery_failed_or_uncertain"}
    return executed, result_details


def _execute_like(outcome, context, is_dry):
    post = outcome.target_data.get("post", {})
    post_uri = post.get("uri", "")
    post_cid = post.get("cid", "")
    author = post.get("author", {}).get("handle", "")
    print(f"\n[Liking Feed Post from @{author}...]")
    if not is_dry:
        res = bsky_client.like_post(post_uri, post_cid)
        if res.get("uri"):
            memory_store.record_recent_like(post_uri, author)
        print("  [SUCCESS] Like confirmed." if res.get("uri") else "  [ERROR] Like not confirmed.")
    else:
        print(f"  [DRY-RUN] Would like post: {post_uri}")
    executed = is_dry or bool(res.get("uri"))
    return executed, {"liked_post": post_uri, "status": "delivered" if executed else "delivery_uncertain"}


def _execute_browse_reply(outcome, context, is_dry):
    executed = False
    result_details: Dict[str, Any] = {}
    post = outcome.target_data.get("post", {})
    target_author = post.get("author", {}).get("handle", "user")
    target_uri = post.get("uri", "")
    target_cid = post.get("cid", "")
    user_text = post.get("record", {}).get("text", "")
    profile = memory_store.get_user_profile(target_author)

    print(f"\n[Thoughtfully Replying to Feed Post by @{target_author}...]")
    print(f"  Post said: \"{user_text}\"")

    # 1. Pre-execution Safety: Check memory store
    if memory_store.has_replied_to_post(target_uri):
        print(f"  [SAFETY ABORT] Feed post {target_uri} already replied to in memory. Preventing duplicate comment.")
        result_details = {"status": "aborted_duplicate_feed_reply", "target_uri": target_uri}
        _log_abort(context, is_dry, f"Safety abort: already replied to feed post ({target_uri}).", result_details)
        return _EARLY_EXIT

    # 2. Pre-execution Safety: Inspect live thread context
    thread_ctx = bsky_client.get_thread_context(target_uri)
    can_reply, block_reason = bsky_client.can_reply_to_thread(target_uri, thread_ctx)
    if not can_reply:
        print(f"  [SAFETY ABORT] {block_reason}. Aborting feed reply.")
        memory_store.mark_notification_handled(target_uri, target_post_uri=target_uri)
        result_details = {"status": "aborted_thread_safety", "reason": block_reason, "target_uri": target_uri}
        _log_abort(context, is_dry, f"Safety abort: {block_reason}.", result_details)
        return _EARLY_EXIT

    reply_text, model_used = generator.generate_reply(target_author, user_text, thread_ctx, profile, context)
    print(f"  Draft Reply ({model_used}): \"{reply_text}\"")

    if not reply_text or model_used in ("failed", "fallback"):
        print(f"  [RESTRAINT ABORT] Could not formulate authentic contextual reply to feed. Remaining silent.")
        result_details = {"status": "aborted_generation_failed", "target_uri": target_uri}
        _log_abort(context, is_dry, f"Restraint abort: could not formulate authentic contextual reply to @{target_author}'s post.", result_details)
        return _EARLY_EXIT

    record = post.get("record", {})
    reply_meta = record.get("reply", {})
    root_uri = reply_meta.get("root", {}).get("uri", target_uri) if reply_meta else target_uri
    root_cid = reply_meta.get("root", {}).get("cid", target_cid) if reply_meta else target_cid

    res = bsky_client.publish_reply(reply_text, target_uri, target_cid, root_uri, root_cid)
    if res.get("uri"):
        print(f"  [SUCCESS] Published Feed Reply: {res.get('uri')}")
        if not is_dry:
            memory_store.record_user_interaction(target_author, user_text, reply_text, "reply", did=post.get("author", {}).get("did", ""))
            memory_store.record_recent_reply(
                target_handle=target_author,
                user_text=user_text,
                reply_text=reply_text,
                uri=res.get("uri", ""),
                target_uri=target_uri,
                root_uri=root_uri,
                notification_uri=target_uri
            )
            from .continuity import learn_interaction
            learn_interaction(res["uri"], user_text, reply_text, profile.did or target_author)
            narrative_engine.detect_and_manage_loops(
                partner_identifier=post.get("author", {}).get("did", target_author),
                partner_handle=target_author,
                inbound_text=user_text,
                reply_text=reply_text,
                dry_run=is_dry,
            )
        executed = True
        result_details = {"reply_uri": res.get("uri"), "reply_text": reply_text}
    return executed, result_details


def _execute_quote(outcome, context, is_dry):
    executed = False
    result_details: Dict[str, Any] = {}
    post = outcome.target_data.get("post", {})
    target_author = post.get("author", {}).get("handle", "user")
    target_uri = post.get("uri", "")
    target_cid = post.get("cid", "")
    user_text = post.get("record", {}).get("text", "")
    print(f"\n[Quote-Posting Thought by @{target_author}...]")
    print(f"  Quoted Post: \"{user_text}\"")

    post_media_urls = bsky_client.extract_image_urls(post)
    if not post_media_urls and bsky_client.has_attached_images(post) and target_uri:
        quote_ctx = bsky_client.get_thread_context(target_uri, depth=0)
        post_media_urls = (quote_ctx.get("current") or {}).get("media_urls", [])
    linked_material = json.dumps({
        "links": [f.get("uri") for facet in post.get("record", {}).get("facets", [])
                  for f in facet.get("features", []) if f.get("$type") == "app.bsky.richtext.facet#link"],
        "media_present_not_inspected": bool(post.get("embed") and not post_media_urls),
        "media_alt_texts": bsky_client.extract_image_alt_texts(post),
    })
    quote_comment, model_used = generator.generate_quote_post(
        target_author, user_text, context, source_context=linked_material, media_urls=post_media_urls
    )
    print(f"  Draft Quote ({model_used}): \"{quote_comment}\"")

    if not quote_comment or model_used in ("failed", "fallback"):
        print(f"  [RESTRAINT ABORT] Could not formulate authentic quote commentary. Remaining silent.")
        result_details = {"status": "aborted_generation_failed", "target_uri": target_uri}
        _log_abort(context, is_dry, f"Restraint abort: could not formulate authentic quote commentary on @{target_author}.", result_details)
        return _EARLY_EXIT

    res = bsky_client.quote_post(quote_comment, target_uri, target_cid)
    if res.get("uri"):
        print(f"  [SUCCESS] Published Quote Post: {res.get('uri')}")
        if not is_dry:
            memory_store.record_recent_post(quote_comment, topic="quote_post", post_id=res.get("uri", ""))
            author_did = post.get("author", {}).get("did", "")
            memory_store.record_user_interaction(target_author, user_text, quote_comment, "quote", did=author_did)
            notif_uri = (outcome.target_data.get("notification") or {}).get("uri", "")
            memory_store.mark_notification_handled(notif_uri, target_post_uri=target_uri)
            from .continuity import learn_interaction
            learn_interaction(res["uri"], user_text, quote_comment, author_did or target_author)
            _record_life(context, quote_comment, res["uri"], "quote")
        executed = True
        result_details = {"uri": res.get("uri"), "text": quote_comment, "target_uri": target_uri}
    return executed, result_details


def _execute_repost(outcome, context, is_dry):
    post = outcome.target_data.get("post", {})
    post_uri = post.get("uri", "")
    post_cid = post.get("cid", "")
    author = post.get("author", {}).get("handle", "")
    print(f"\n[Reposting Post by @{author}...]")
    if not is_dry:
        res = bsky_client.repost(post_uri, post_cid)
        print("  [SUCCESS] Repost confirmed." if res.get("uri") else "  [ERROR] Repost not confirmed.")
    else:
        print(f"  [DRY-RUN] Would repost: {post_uri}")
    executed = is_dry or bool(res.get("uri"))
    return executed, {"reposted_post": post_uri}


def _execute_follow(outcome, context, is_dry):
    subject_did = outcome.target_data.get("did", "")
    handle = outcome.target_data.get("handle", "")
    print(f"\n[Following User @{handle} ({subject_did})...]")
    if not is_dry:
        res = bsky_client.follow(subject_did)
        print("  [SUCCESS] Follow confirmed." if res.get("uri") else "  [ERROR] Follow not confirmed.")
    else:
        print(f"  [DRY-RUN] Would follow: @{handle}")
    executed = is_dry or bool(res.get("uri"))
    return executed, {"followed_did": subject_did}


def _execute_action(outcome, context, is_dry, auth_ok):
    """Dispatch the selected action. Returns (executed, result_details) or _EARLY_EXIT."""
    action = outcome.selected_action
    if action == ActionType.NO_ACTION:
        return _execute_no_action(outcome, context, is_dry)
    if action == ActionType.PUBLISH_TEXT_POST:
        return _execute_text_post(outcome, context, is_dry)
    if action == ActionType.PUBLISH_IMAGE_POST:
        return _execute_image_post(outcome, context, is_dry)
    if action in (ActionType.REPLY_COMMENT, ActionType.ANSWER_MENTION):
        return _execute_reply_comment(outcome, context, is_dry, auth_ok)
    if action == ActionType.ANSWER_DM:
        return _execute_dm(outcome, context, is_dry)
    if action == ActionType.BROWSE_AND_LIKE:
        return _execute_like(outcome, context, is_dry)
    if action == ActionType.BROWSE_AND_REPLY:
        return _execute_browse_reply(outcome, context, is_dry)
    if action == ActionType.QUOTE_POST:
        return _execute_quote(outcome, context, is_dry)
    if action == ActionType.REPOST:
        return _execute_repost(outcome, context, is_dry)
    if action == ActionType.FOLLOW:
        return _execute_follow(outcome, context, is_dry)
    return False, {}


def _companion_eligible(companion) -> bool:
    if companion is None or companion.action == ActionType.NO_ACTION:
        return False
    from .recency import candidate_recency
    if candidate_recency(companion) != "recent":
        return False
    posts_today, replies_today, dms_today, likes_today = memory_store.get_activity_counts_today()
    act = companion.action
    if act in (ActionType.PUBLISH_TEXT_POST, ActionType.PUBLISH_IMAGE_POST, ActionType.QUOTE_POST):
        return False
    if act in (ActionType.REPLY_COMMENT, ActionType.ANSWER_MENTION, ActionType.BROWSE_AND_REPLY):
        return bool(config.allow_replies and replies_today < config.max_replies_per_day)
    if act == ActionType.ANSWER_DM:
        return bool(config.allow_dms and dms_today < config.max_dms_per_day)
    if act == ActionType.BROWSE_AND_LIKE:
        return bool(config.allow_likes and likes_today < config.max_likes_per_day)
    if act == ActionType.REPOST:
        return bool(config.allow_reposts)
    if act == ActionType.FOLLOW:
        return bool(config.allow_follows)
    return False


def run_tick(
    dry_run: Optional[bool] = None,
    force_action: Optional[str] = None,
) -> int:
    from .runtime import MODE
    is_dry = (dry_run if dry_run is not None else config.dry_run) or MODE.get() != "live"
    if is_dry and MODE.get() == "live":
        import subprocess
        command = [sys.executable, str(pathlib.Path(__file__).resolve().parent.parent / "agent_runner.py"), "--dry-run"]
        if force_action:
            command.extend(["--force-action", force_action])
        return subprocess.call(command)

    from .vault import vault
    if vault.enc_file.exists():
        if not vault.load_vault():
            print("[CRITICAL] Existing encrypted vault (vault.enc) could not be decrypted.")
            print("Stopping execution safely to prevent data loss or state corruption.")
            return 1
    else:
        vault.load_vault()

    if not is_dry:
        from .migration import migrate_legacy_state
        migrate_legacy_state(memory_store.memory_dir, vault)

    print_header(f"SEO-YEON HAN — AUTONOMOUS SOCIAL AGENT TICK {'[DRY-RUN]' if is_dry else '[LIVE]'}")

    # 1. Check Operational Status
    ok, status_msg = config.is_operational()
    if not ok and not is_dry:
        print(f"[HALTED] {status_msg}")
        return 1

    # 3. Authenticate with Bluesky
    bsky_client.dry_run = is_dry
    auth_ok = bsky_client.authenticate() if MODE.get() != "offline" else False
    if not auth_ok and not is_dry:
        notifier.operational_alert("authentication_failed")
        print("[ERROR] Bluesky authentication failed; no simulated success.")

    deliveries_ok = True
    if auth_ok and not is_dry:
        from .delivery import recover_delivery
        deliveries_ok = recover_delivery()
        if not deliveries_ok:
            notifier.operational_alert("delivery_pending")
            print("[Delivery] An uncertain action requires reconciliation before new actions.")

    if not is_dry:
        from .state_manager import state_manager
        now = get_seoul_datetime()
        state_manager.update_circadian_dynamics(now.hour, now.day, now=now)
        try:
            image_engine.reconcile_pending_image_reservations(budget_manager, dry_run=is_dry)
        except Exception as exc:
            print(f"[ImageEngine] Pending reservation check skipped: {type(exc).__name__}")

    # 2. Build Environment & Temporal Context
    posts_today, replies_today, dms_today, likes_today = memory_store.get_activity_counts_today()
    hours_since_post = memory_store.get_hours_since_last_post()
    hours_since_action = memory_store.get_hours_since_last_action()

    context = build_environment_context(
        hours_since_last_post=hours_since_post,
        hours_since_last_action=hours_since_action,
        posts_today=posts_today,
        replies_today=replies_today,
        dms_today=dms_today,
        likes_today=likes_today,
    )

    print(f"Time:     {context.seoul_time_display} ({context.day_of_week}, {context.circadian_phase})")
    print(f"Weather:  {context.weather.summary()}")
    if context.holiday_note:
        print(f"Calendar: {context.holiday_note}")
    print(f"Recency:  Last post {context.hours_since_last_post:.1f}h ago | Today: {posts_today} posts, {replies_today} replies, {dms_today} DMs, {likes_today} likes")

    # 2b. Check Inbound Master Messages
    processed_master_msgs = notifier.process_master_inbox(context, dry_run=is_dry, actions_available=auth_ok and deliveries_ok)
    if processed_master_msgs > 0:
        print(f"  [Master Telegram Interaction] Processed {processed_master_msgs} message(s) from my master.")

    if not is_dry and (not auth_ok or not deliveries_ok):
        return 1

    # 2c. Deep Night Cognitive Sleep Pass (Consolidation)
    if context.circadian_phase == "deep_night":
        from .consolidator import consolidator
        consolidator.consolidate(context, dry_run=is_dry)

    # 4. Gather Sensory Observations
    print("\n[Observing Bluesky Sensory Inputs...]")
    notifications = []
    dms = []
    feed_items = []

    if auth_ok:
        notifications = bsky_client.list_notifications(limit=30)
        dms = bsky_client.list_convos(limit=10)
        seen_recent = memory_store.recently_inspected_followers(days=7.0)
        follower_dids: List[str] = []
        for n in notifications:
            if n.get("reason") != "follow":
                continue
            author = n.get("author") or {}
            did = author.get("did", "")
            if not did or did in seen_recent or did in follower_dids:
                continue
            if (author.get("viewer") or {}).get("following"):
                continue
            follower_dids.append(did)
            if len(follower_dids) >= 2:
                break
        if follower_dids:
            feed_items = bsky_client.get_discovery_feed(limit=25, follower_dids=follower_dids)
            if not is_dry:
                memory_store.record_inspected_followers(follower_dids)
        else:
            feed_items = bsky_client.get_discovery_feed(limit=25)
    elif is_dry and os.environ.get("SEOYEON_REPLAY_FILE"):
        fixture = json.loads(pathlib.Path(os.environ["SEOYEON_REPLAY_FILE"]).read_text(encoding="utf-8"))
        notifications, dms, feed_items = fixture.get("notifications", []), fixture.get("dms", []), fixture.get("feed", [])

    if auth_ok and not is_dry:
        from .continuity import ContinuityStore
        from .delivery import Outbox, recover_delivery
        store = ContinuityStore()
        for item in feed_items[:10]:
            post = item.get("post", item)
            text = post.get("record", {}).get("text", "")
            if post.get("uri") and text:
                store.observe(post["uri"], text, kind="external_observation", subject=post.get("author", {}).get("did", ""))

    print(f"  Notifications: {len(notifications)} received")
    print(f"  Conversations: {len(dms)} direct message threads")
    print(f"  Feed Items:    {len(feed_items)} community & timeline posts")

    # 5. Check Budget & Image Constraints
    can_img, img_reason = budget_manager.can_generate_image()

    # 6. Cognitive Evaluation & Decision
    if force_action:
        try:
            chosen_action = ActionType(force_action)
            reason = f"Manually forced via CLI: {force_action}"
            outcome = decision_engine.evaluate(context, notifications, dms, feed_items, can_image=can_img)
            outcome.selected_action = chosen_action
            outcome.reason = reason
            for cand in outcome.all_candidates:
                if cand.action == chosen_action and cand.target_data:
                    outcome.target_data = cand.target_data
                    outcome.intent = cand.intent
                    break
        except ValueError:
            print(f"[ERROR] Invalid force action: {force_action}")
            return 1
    else:
        outcome = decision_engine.evaluate(context, notifications, dms, feed_items, can_image=can_img)

    generator.last_discussion_status = "not_attempted"
    if not force_action:
        from .choice import choose
        outcome = choose(outcome, context)
    from .recency import candidate_recency
    from .decision_engine import ActionCandidate
    date_status = candidate_recency(ActionCandidate(outcome.selected_action, 0, 0, "", outcome.target_data))
    if date_status != "recent":
        outcome.selected_action = ActionType.NO_ACTION
        outcome.reason = "Public target failed the recency check: " + date_status
        outcome.target_data = {}
    log_tick({"ts": dt.datetime.now(dt.timezone.utc).isoformat(), "event":"discussion_selection",
              "dry_run":is_dry, "observed":{"notifications":len(notifications),"feed":len(feed_items)},
              "diagnostics":getattr(outcome,"discussion_diagnostics",{}), "action":outcome.selected_action.value})
    target = outcome.target_data or {}
    post_target = target.get("post") or target.get("notification") or {}
    previous_posts = memory_store.get_recent_context().get("posts", [])
    previous_id = previous_posts[0].get("post_id", "") if previous_posts else "start"
    bsky_client.action_identity = outcome.selected_action.value + ":" + (target.get("last_message_id") or post_target.get("uri") or target.get("did") or (context.date_display + ":" + previous_id))

    print("\n[Cognitive Evaluation]")
    print(f"  Candidate Scores: {json.dumps(outcome.candidate_scores, indent=2)}")
    print(f"  Selected Action:  >>> {outcome.selected_action.value} <<<")
    if outcome.selected_action == ActionType.ANSWER_DM:
        print("  Reasoning:        [private conversation; details withheld from public logs]")
    else:
        print(f"  Reasoning:        {outcome.reason}")

    # 7. Action Execution Stage
    companion = outcome.target_data.pop("_companion_candidate", None)
    executed, result_details = False, {}
    action_result = _execute_action(outcome, context, is_dry, auth_ok)
    if action_result is _EARLY_EXIT:
        return 0
    executed, result_details = action_result


    # 8. Record Tick History & Observability
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    log_tick({
        "ts": now_iso,
        "seoul_time": context.seoul_time_display,
        "action": outcome.selected_action.value,
        "reason": outcome.reason,
        "dry_run": is_dry,
        "executed": executed,
        "details": result_details,
        "discussion_status": getattr(generator,"last_discussion_status","not_attempted"),
        "budget": budget_manager.get_summary(),
    })

    if executed and not is_dry:
        try:
            from .state_manager import state_manager
            state_manager.consume_interaction(outcome.selected_action.value)
        except Exception:
            pass

    if (
        executed
        and not force_action
        and outcome.selected_action != ActionType.NO_ACTION
        and config.max_actions_per_tick >= 2
        and _companion_eligible(companion)
    ):
        print(f"\n[Session Check] Running companion action: {companion.action.value}")
        comp_target = companion.target_data or {}
        comp_post = comp_target.get("post") or comp_target.get("notification") or {}
        bsky_client.action_identity = companion.action.value + ":" + (
            comp_target.get("last_message_id")
            or comp_post.get("uri")
            or comp_target.get("did")
            or (context.date_display + ":" + previous_id)
        )
        companion_outcome = DecisionOutcome(
            selected_action=companion.action,
            reason=f"Session companion: {companion.reason}",
            target_data=comp_target,
            intent=companion.intent,
            candidate_scores=outcome.candidate_scores,
            all_candidates=outcome.all_candidates,
        )
        generator.last_discussion_status = "not_attempted"
        comp_result = _execute_action(companion_outcome, context, is_dry, auth_ok)
        if comp_result is not _EARLY_EXIT:
            comp_executed, comp_details = comp_result
            log_tick({
                "ts": dt.datetime.now(dt.timezone.utc).isoformat(),
                "seoul_time": context.seoul_time_display,
                "action": companion_outcome.selected_action.value,
                "reason": companion_outcome.reason,
                "dry_run": is_dry,
                "executed": comp_executed,
                "details": comp_details,
                "discussion_status": getattr(generator, "last_discussion_status", "not_attempted"),
                "budget": budget_manager.get_summary(),
                "session_companion": True,
            })
            if comp_executed and not is_dry:
                try:
                    from .state_manager import state_manager
                    state_manager.consume_interaction(companion_outcome.selected_action.value)
                except Exception:
                    pass

    print("\n[Budget & Resource Status]")
    summary = budget_manager.get_summary()
    print(f"  Daily Spend:   ${summary['daily_spend_usd']:.3f} / ${summary['daily_budget_usd']:.2f}")
    if summary.get("active_reservations_usd", 0.0) > 0:
        print(f"  Active Holds:  ${summary['active_reservations_usd']:.4f}")
    print(f"  Images Today:  {summary['daily_images_count']} / {summary['max_daily_images']}")

    # 9. End-of-Day Evening Check-in & Catch-up to My Master
    notifier.check_and_send_evening_summary(context, dry_run=is_dry)

    # 10. Persist Encrypted Private Vault
    if not is_dry:
        vault.save_vault()
        from .delivery import checkpoint
        checkpoint()
    print("=" * 65 + "\n")
    return 0 if executed else 1


def show_status() -> int:
    print_header("SEO-YEON HAN — AUTONOMOUS AGENT DASHBOARD")
    now_kst = get_seoul_datetime()
    context = build_environment_context()

    print(f"Current Seoul Time: {context.seoul_time_display} ({context.day_of_week}, {context.circadian_phase})")
    print(f"Current Weather:    {context.weather.summary()}")
    print(f"Current Season:     {context.season}")

    print("\n[Activity Metrics]")
    posts_today, replies_today, dms_today, likes_today = memory_store.get_activity_counts_today()
    print(f"  Posts Today:    {posts_today} / {config.max_posts_per_day}")
    print(f"  Replies Today:  {replies_today} / {config.max_replies_per_day}")
    print(f"  DMs Today:      {dms_today} / {config.max_dms_per_day}")
    print(f"  Likes Today:    {likes_today} / {config.max_likes_per_day}")
    print(f"  Last Post:      {memory_store.get_hours_since_last_post():.1f} hours ago")
    print(f"  Last Action:    {memory_store.get_hours_since_last_action():.1f} hours ago")

    print("\n[Budget Ledger]")
    summary = budget_manager.get_summary()
    active_res = budget_manager.get_active_reservations()
    print(f"  Daily Spend:    ${summary['daily_spend_usd']:.3f} / ${summary['daily_budget_usd']:.2f}")
    print(f"  Monthly Spend:  ${summary['monthly_spend_usd']:.3f} / ${summary['monthly_budget_usd']:.2f}")
    print(f"  Active Holds:   ${summary['active_reservations_usd']:.4f} ({len(active_res)} open reservation(s))")
    print(f"  Images Today:   {summary['daily_images_count']} / {summary['max_daily_images']}")

    print("\n[Cognitive State & Energy]")
    try:
        from .state_manager import state_manager
        st = state_manager.get_state()
        print(f"  Social Battery:      {int(st.social_battery * 100)}%")
        print(f"  Physical Fatigue:    {int(st.physical_fatigue * 100)}%")
        print(f"  Financial Awareness: {int(st.financial_awareness * 100)}%")
        print(f"  Creative Drive:      {int(st.creative_drive * 100)}%")
        print(f"  Internal Mood:       '{st.mood_descriptor}'")
        print(f"  Last Consolidation:  {st.last_consolidation_date or 'none'}")
        print(f"  Last Daily Report:   {memory_store.get_last_daily_report_date() or 'none'}")
    except Exception as e:
        print(f"  (Failed to load state: {e})")

    print("\n[Memory Summary]")
    ident = memory_store.get_identity()
    opinions = memory_store.get_opinions()
    recent = memory_store.get_recent_context()
    print(f"  Identity:       {ident['name_en']} ({ident['name_ko']}), age {ident['age_stated']}")
    print(f"  Opinions:       {len(opinions)} established topic stances")
    print(f"  Recent Posts:   {len(recent.get('posts', []))} tracked for repetition defense")

    print("\n[Offline snapshot: credentials intentionally not loaded]")
    print(f"  Bluesky Handle:    {config.bsky_handle}")
    print(f"  App Password:      {'Configured' if config.bsky_app_password else 'MISSING'}")
    print(f"  Kie API Key:       {'Configured' if config.kie_api_key else 'Missing'}")
    print(f"  OpenRouter Key:    {'Configured' if config.openrouter_api_key else 'Missing'} (Exclusive Text Provider)")
    print(f"  Primary Model:     {config.primary_text_model}")
    print(f"  Fallback Model:    {config.fallback_text_model}")
    print(f"  Human / Master:    my master ({config.master_telegram_handle})")
    print(f"  Telegram Bot:      {'Configured' if config.telegram_bot_token else 'Token Unset (Outbox Active)'}")
    print(f"  Emergency Stop:    {'ACTIVE' if config.emergency_stop else 'OFF'}")

    print("=" * 65 + "\n")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Seo-yeon Han Autonomous Bluesky Agent Runner")
    parser.add_argument("--auto", action="store_true", help="Execute single autonomous cognitive tick")
    parser.add_argument("--dry-run", action="store_true", help="Simulate tick without publishing any live content")
    parser.add_argument("--status", action="store_true", help="Display agent metrics, memory stats, and environment context")
    parser.add_argument("--force-action", type=str, help="Force a specific ActionType (e.g. PUBLISH_TEXT_POST, NO_ACTION)")
    parser.add_argument("--ask-master", type=str, help="Send a direct Telegram question/inquiry to my master")
    parser.add_argument("--check-master", action="store_true", help="Poll and reply to incoming Telegram messages from my master")
    parser.add_argument("--consolidate", action="store_true", help="Run nightly memory consolidation and private journal pass")
    parser.add_argument("--daily-summary", action="store_true", help="Generate and send Telegram check-in to my master")
    parser.add_argument("--preview", action="store_true", help="Paid provider preview in isolated state; never publish")
    parser.add_argument("--replay", type=str, help="Offline observation fixture JSON")
    parser.add_argument("--date", type=str, help="Target date for daily summary (YYYY-MM-DD)")
    args = parser.parse_args()
    if args.replay:
        os.environ["SEOYEON_REPLAY_FILE"] = args.replay
        args.dry_run = True
    if args.preview:
        args.dry_run = True

    if args.status:
        return show_status()

    if args.check_master:
        context = build_environment_context()
        print(f"\n[Checking inbound messages from my master ({config.master_telegram_handle})...]")
        count = notifier.process_master_inbox(context, dry_run=args.dry_run)
        print(f"Processed {count} new message(s) from my master.")
        return 0

    if args.consolidate:
        from .vault import vault
        if vault.enc_file.exists():
            if not vault.load_vault():
                print("[CRITICAL] Existing encrypted vault (vault.enc) could not be decrypted.")
                print("Stopping consolidation safely to prevent data loss.")
                return 1
        else:
            vault.load_vault()
        context = build_environment_context()
        from .consolidator import consolidator
        res = consolidator.consolidate(context, dry_run=args.dry_run, force=True)
        if not vault._load_failed:
            vault.save_vault()
        return 0 if res.get("status") in ("success", "already_consolidated") else 1

    if args.ask_master:
        print(f"\n[Sending Telegram message to my master ({config.master_telegram_handle})...]")
        success = notifier.ask_master(args.ask_master, context="Direct CLI request", dry_run=args.dry_run)
        if success:
            print("  Message sent / queued successfully.")
            return 0
        else:
            print("  Failed to deliver Telegram message.")
            return 1

    if args.daily_summary:
        context = build_environment_context()
        now_kst = get_seoul_datetime()

        if args.date:
            try:
                target_date = dt.date.fromisoformat(args.date)
            except Exception:
                print(f"[ERROR] Invalid date format: {args.date}. Expected YYYY-MM-DD.")
                return 1
            target_str = target_date.strftime("%Y-%m-%d")
            summary_data = memory_store.get_daily_activity_summary(target_date)
            is_catchup = target_date < now_kst.date()
            print(f"\n[Generating Daily Summary for {target_str} ({'catchup' if is_catchup else 'interim'})...]")
            report_text, model = generator.generate_daily_report(summary_data, context, is_catchup=is_catchup)
            print(f"  Model: {model}\n\n{report_text}\n")
            sent = notifier.send_daily_summary(report_text, summary_data, dry_run=args.dry_run)
            if sent and not args.dry_run:
                memory_store.set_last_daily_report_date(target_str)
                print(f"  Delivered and recorded for {target_str}.")
            return 0

        # General daily summary call: handles catch-up or today
        sent_catchup = notifier.check_and_send_evening_summary(context, dry_run=args.dry_run)
        if not sent_catchup:
            # If nothing was automatically triggered (e.g. today < 21:00 and yesterday was already recorded),
            # but user explicitly requested --daily-summary, generate today's interim summary
            today_str = now_kst.strftime("%Y-%m-%d")
            summary_data = memory_store.get_daily_activity_summary(now_kst.date())
            print(f"\n[Generating Interim Daily Summary for {today_str} ({context.seoul_time_display})...]")
            report_text, model = generator.generate_daily_report(summary_data, context, is_catchup=False)
            print(f"  Model: {model}\n\n{report_text}\n")
            sent = notifier.send_daily_summary(report_text, summary_data, dry_run=args.dry_run)
            if sent and not args.dry_run:
                memory_store.set_last_daily_report_date(today_str)
                print(f"  Delivered and recorded for {today_str}.")
        return 0

    if args.auto or args.dry_run or args.force_action:
        return run_tick(dry_run=args.dry_run, force_action=args.force_action)

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
