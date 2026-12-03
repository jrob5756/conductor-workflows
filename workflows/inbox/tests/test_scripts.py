from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import cards  # noqa: E402
import deliver  # noqa: E402
import dispatch  # noqa: E402
import poll  # noqa: E402
from common import empty_state, to_iso  # noqa: E402

NOW = datetime(2026, 12, 3, 18, 0, tzinfo=timezone.utc)
ME = {"id": "me-id", "name": "Pat Doe", "upn": "pat@contoso.com", "domain": "contoso.com"}


def iso(minutes_ago: float) -> str:
    return to_iso(NOW - timedelta(minutes=minutes_ago))


def msg(mid, sender_id, minutes_ago, text="hello", name="Alex"):
    return {"id": mid, "createdDateTime": iso(minutes_ago), "from": {"id": sender_id, "displayName": name},
            "body": {"contentType": "html", "content": f"<p>{text}</p>"}}


def trigger(mid="m1", minutes_ago=20, text="where does the retry policy live?"):
    return {"id": mid, "trigger_at": iso(minutes_ago), "question": text, "preview": text, "unread": True,
            "reply": {"type": "teams_chat", "chat_id": "19:a_b@unq.gbl.spaces"}, "web_link": "https://teams.microsoft.com/x"}


BASE = {"source": "chat", "kind": "direct", "chat_id": "19:a_b@unq.gbl.spaces", "label": "Alex", "sender": "Alex"}


class ThreadRulesTests(unittest.TestCase):
    def setUp(self):
        self.state = empty_state()

    def test_new_message_opens_a_pending_thread_once(self):
        thread = poll.record_trigger(self.state, "chat:x", BASE, trigger(), NOW)
        self.assertEqual(thread["status"], "pending")
        self.assertIsNone(poll.record_trigger(self.state, "chat:x", BASE, trigger(), NOW))

    def test_muted_and_cooling_threads_ignore_new_messages(self):
        thread = poll.record_trigger(self.state, "chat:x", BASE, trigger("m1"), NOW)
        thread.update(status="muted", muted=True)
        self.assertIsNone(poll.record_trigger(self.state, "chat:x", BASE, trigger("m2"), NOW))
        thread.update(status="replied", muted=False, cooldown_until=to_iso(NOW + timedelta(hours=1)))
        self.assertIsNone(poll.record_trigger(self.state, "chat:x", BASE, trigger("m3"), NOW))
        thread["cooldown_until"] = iso(1)
        self.assertEqual(poll.record_trigger(self.state, "chat:x", BASE, trigger("m4"), NOW)["status"], "pending")

    def test_follow_up_on_an_open_card_reuses_the_card(self):
        thread = poll.record_trigger(self.state, "chat:x", BASE, trigger("m1"), NOW)
        thread.update(status="skipped", card_id="card-1")
        thread = poll.record_trigger(self.state, "chat:x", BASE, trigger("m2"), NOW)
        self.assertEqual((thread["status"], thread["card_id"]), ("pending", "card-1"))

    def test_a_bad_draft_stops_follow_ups(self):
        thread = poll.record_trigger(self.state, "chat:x", BASE, trigger("m1"), NOW)
        thread.update(status="drafted", no_followups=True)
        self.assertIsNone(poll.record_trigger(self.state, "chat:x", BASE, trigger("m2"), NOW))

    def test_replying_or_reading_closes_threads_and_their_cards(self):
        changes = poll.Changes()
        skipped = poll.record_trigger(self.state, "chat:a", BASE, trigger(), NOW)
        skipped.update(status="skipped", card_id="c1")
        self.state["cards"]["c1"] = "chat:a"
        poll.close_thread(self.state, skipped, "read", changes, NOW)
        self.assertEqual((skipped["status"], changes.deletes), ("read", {"c1"}))

        drafted = poll.record_trigger(self.state, "chat:b", BASE, trigger(), NOW)
        drafted.update(status="drafted", card_id="c2")
        poll.close_thread(self.state, drafted, "read", changes, NOW)
        self.assertEqual(drafted["status"], "drafted", "reading a drafted thread (e.g. via Open reply) keeps the draft")
        poll.close_thread(self.state, drafted, "replied", changes, NOW, cooldown_seconds=3600)
        self.assertEqual(drafted["status"], "replied")
        self.assertIn("c2", changes.updates)
        self.assertTrue(drafted["cooldown_until"])

        running = poll.record_trigger(self.state, "chat:c", BASE, trigger(), NOW)
        running["status"] = "researching"
        poll.close_thread(self.state, running, "replied", changes, NOW)
        self.assertTrue(running["superseded"])

    def test_gate_waits_for_quiet_unread_threads(self):
        quiet = poll.record_trigger(self.state, "chat:q", BASE, trigger(minutes_ago=20), NOW)
        poll.record_trigger(self.state, "chat:busy", BASE, trigger(minutes_ago=2), NOW)
        read = poll.record_trigger(self.state, "chat:r", BASE, {**trigger(minutes_ago=30), "unread": False}, NOW)
        batch = poll.select_for_gate(self.state, 600, NOW)
        self.assertEqual([t["key"] for t in batch], [quiet["key"]])
        self.assertNotIn(read, batch)

    def test_split_after_mine_keeps_only_unanswered_messages(self):
        messages = [msg("1", "alex", 30, "q1"), msg("2", "me-id", 25, "a1", "Pat Doe"),
                    msg("3", "alex", 10, "q2"), {"id": "4", "from": None, "createdDateTime": iso(5), "body": {}}]
        last_mine, before, after = poll.split_after_mine(messages, "me-id")
        self.assertEqual(last_mine, iso(25))
        self.assertEqual([m["id"] for m in after], ["3"])
        self.assertEqual([m["id"] for m in before], ["1", "2"])


class ReactionTests(unittest.TestCase):
    def setUp(self):
        self.state = empty_state()
        self.thread = poll.record_trigger(self.state, "chat:x", BASE, trigger(), NOW)
        self.thread.update(card_id="c1", gate_reason="scheduling")
        self.state["cards"]["c1"] = "chat:x"

    def react(self, emoji, user="me-id", at="2026-12-03T17:00:00Z"):
        card = {"id": "c1", "reactions": [{"reactionType": emoji, "userId": user, "createdDateTime": at}]}
        return poll.apply_reactions(self.state, ME, [card], poll.Changes(), NOW)

    def test_thumbs_up_on_a_skipped_card_requests_research_and_teaches_the_gate(self):
        self.thread["status"] = "skipped"
        self.react("👍")
        self.assertEqual(self.thread["status"], "requested")
        self.assertEqual(self.state["gate_examples"][-1]["user_wanted"], "research")
        self.thread["status"] = "skipped"
        self.react("👍")  # same reaction again: already applied
        self.assertEqual(self.thread["status"], "skipped")

    def test_only_your_reactions_count_and_mute_wins(self):
        self.thread["status"] = "skipped"
        self.react("👍", user="someone-else")
        self.assertEqual(self.thread["status"], "skipped")
        self.react("🔇")
        self.assertEqual((self.thread["status"], self.thread["muted"]), ("muted", True))

    def test_thumbs_down_on_a_draft_records_feedback_and_stops_follow_ups(self):
        self.thread["status"] = "drafted"
        self.react("👎")
        self.assertTrue(self.thread["no_followups"])
        self.assertEqual(self.thread["feedback"][-1]["rating"], "bad")


class MailFilterTests(unittest.TestCase):
    def mail(self, sender="alex@contoso.com", to=("pat@contoso.com",), **extra):
        return {"from": {"emailAddress": {"address": sender}}, "inferenceClassification": "focused",
                "toRecipients": [{"emailAddress": {"address": a}} for a in to], **extra}

    def test_only_focused_internal_human_mail_to_you(self):
        self.assertTrue(poll.is_candidate_mail(self.mail(), ME, internal_only=True))
        self.assertFalse(poll.is_candidate_mail(self.mail(to=("team@contoso.com",)), ME, internal_only=True))
        self.assertFalse(poll.is_candidate_mail(self.mail(sender="azure-noreply@contoso.com"), ME, internal_only=True))
        self.assertFalse(poll.is_candidate_mail(self.mail(sender="x@evil.example"), ME, internal_only=True))
        self.assertTrue(poll.is_candidate_mail(self.mail(sender="x@partner.example"), ME, internal_only=False))
        self.assertFalse(poll.is_candidate_mail(self.mail(inferenceClassification="other"), ME, internal_only=True))
        self.assertFalse(poll.is_candidate_mail(self.mail(isDraft=True), ME, internal_only=True))


class CardTests(unittest.TestCase):
    thread = {"key": "chat:x", "kind": "direct", "sender": "<script>Alex</script>", "trigger_at": iso(12),
              "question": "Is <b>this</b> safe?", "reply": {"type": "teams_chat", "chat_id": "19:a_b@unq.gbl.spaces"},
              "web_link": "javascript:alert(1)"}

    def test_untrusted_text_is_escaped_and_only_http_links_render(self):
        result = {"draft": "Yes <img src=x>", "confidence": "high",
                  "sources": [{"label": "doc", "url": "javascript:bad()"}, {"label": "code", "url": "https://dev.azure.com/x"}]}
        html = cards.render_draft(self.thread, result, {"model": "m", "tokens": 52000, "elapsed": 220}, NOW)
        self.assertNotIn("<script>", html)
        self.assertNotIn("<img", html)
        self.assertNotIn("javascript:", html)
        self.assertIn('<a href="https://dev.azure.com/x">code</a>', html)
        self.assertIn("52k tokens", html)
        self.assertIn("Open reply", html)

    def test_long_drafts_are_trimmed_in_the_reply_link(self):
        url, trimmed = cards.teams_reply_link("19:a_b@unq.gbl.spaces", "word " * 2000)
        self.assertTrue(trimmed)
        self.assertLessEqual(len(url), cards.TEAMS_DEEP_LINK_LIMIT + 20)


class FakeM365:
    def __init__(self):
        self.calls = []
        self.next_id = 0

    def post_card(self, content):
        self.next_id += 1
        self.calls.append(("post", content))
        return f"card-{self.next_id}"

    def update_card(self, card_id, content):
        self.calls.append(("update", card_id))

    def call(self, server, tool, args):
        self.calls.append((server, tool, args))
        return {}


class DispatchTests(unittest.TestCase):
    def test_decisions_skip_or_queue_and_missing_ones_retry_once(self):
        state = empty_state()
        for key in ("a", "b", "c"):
            state["threads"][key] = poll.new_thread(key, {"status": "gating"})
        batch = [{"key": "a"}, {"key": "b"}, {"key": "c"}]
        skipped, queued = dispatch.apply_decisions(state, batch, [
            {"key": "a", "verdict": "research", "reason": "lookup"}, {"key": "b", "verdict": "skip", "reason": "social"}], NOW)
        self.assertEqual(([t["key"] for t in skipped], [t["key"] for t in queued]), (["b"], ["a"]))
        self.assertEqual(state["threads"]["c"]["status"], "pending")

    def test_caps_limit_new_research(self):
        state = empty_state()
        state["research_starts"] = [iso(10)] * 6
        slots, why = dispatch.research_slots(state, {"max_research_per_hour": 6, "max_concurrent_research": 2}, NOW)
        self.assertEqual(slots, 0)
        self.assertIn("hourly", why)

    def test_start_research_launches_a_detached_run_and_tracks_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = empty_state()
            thread = state["threads"]["chat:x"] = poll.new_thread("chat:x", {**BASE, "status": "queued"})
            cfg = {"state_file": str(Path(tmp) / "state.json"), "me": ME, "answer_workflow": "answer.yaml",
                   "repos_dir": tmp, "research_model": "m"}
            seen = {}

            def runner(cmd, **kwargs):
                seen["cmd"] = cmd

                class Proc:
                    returncode = 0
                    stdout = "Dashboard: http://127.0.0.1:5555/\nlogs conductor-inbox-answer-x-abc123ef.bg.stdout.log"
                    stderr = ""
                return Proc()

            error = dispatch.start_research(state, cfg, thread, FakeM365(), NOW, runner=runner)
            self.assertEqual(error, "")
            self.assertIn("--web-bg", seen["cmd"])
            self.assertEqual((thread["status"], thread["run_id"]), ("researching", "abc123ef"))
            self.assertEqual(state["cards"][thread["card_id"]], "chat:x")
            request = Path(tmp) / "requests"
            self.assertEqual(oct(next(request.iterdir()).stat().st_mode & 0o777), "0o600")


class DeliverTests(unittest.TestCase):
    def test_mail_drafts_are_never_sent(self):
        fake = FakeM365()
        deliver.save_mail_draft(fake, {"reply": {"type": "mail", "message_id": "AAMk"}}, "draft")
        (server, tool, args), = fake.calls
        self.assertEqual((server, tool), ("mail", "ReplyAllToMessage"))
        self.assertIs(args["sendImmediately"], False)

    def test_usage_comes_from_the_event_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "conductor-inbox-answer-1-abc.events.jsonl"
            log.write_text("\n".join(json.dumps(e) for e in [
                {"type": "workflow_started", "data": {"inputs": {}}},
                {"type": "agent_completed", "data": {"agent_name": "researcher", "model": "gpt-x", "tokens": 50000, "elapsed": 200.0}},
                {"type": "agent_completed", "data": {"agent_name": "other", "model": "small", "tokens": 1000, "elapsed": 3.0}},
            ]))
            self.assertEqual(deliver.run_usage(log), {"model": "gpt-x", "tokens": 51000, "elapsed": 200.0})


class ParsingTests(unittest.TestCase):
    def test_reaction_kinds(self):
        self.assertEqual([poll.reaction_kind(r) for r in ("👍🏽", "like", "👎", "🔇", "😆")], ["up", "up", "down", "mute", ""])

    def test_channel_reply_root_from_web_link(self):
        link = "https://teams.microsoft.com/l/message/19:c@thread.tacv2/123?context=%7B%22parentMessageId%22%3A%22999%22%7D"
        self.assertEqual(poll.parent_message_id(link), "999")
        self.assertEqual(poll.parent_message_id("https://teams.microsoft.com/l/message/x/1?parentMessageId=42"), "42")

    def test_tool_text_with_a_status_prefix_parses(self):
        from mcp_client import parse_parts
        self.assertEqual(parse_parts(['Profile retrieved.\n{"id": "1"}', "CorrelationId: x"]), {"id": "1"})
        self.assertEqual(parse_parts(['{"rawResponse": "{\\"value\\": []}"}']), {"value": []})


if __name__ == "__main__":
    unittest.main()
