from __future__ import annotations

import json
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

import state_folder  # noqa: F401

import fish_say


class TestLinkedMentions(unittest.TestCase):
    member = "@telegram_1:example.org"
    label = "Test User"

    def preview(self, *args: str) -> dict:
        output = StringIO()
        with patch.object(fish_say, "MatrixClient") as client, patch.object(
            fish_say, "load_config", return_value=fish_say.Config()
        ), redirect_stdout(output):
            room = client.return_value
            room.resolve_room.return_value = "!room:example.org"
            room.room_members.return_value = {self.member: self.label}
            room.api.return_value = {"sender": self.member}
            fish_say.main(["send", "general", "--dry-run", "--no-model-emoji", *args])
            self.assertTrue(all(c.args[0] == "GET" for c in room.api.call_args_list))
        return json.loads(output.getvalue())["payloads"][0]

    def test_native_reply_keeps_plain_body_and_honorific(self):
        body = "@Test User老師，您好！\nhttps://example.org/?a=1&b=2"
        msg = self.preview("--reply-to", "$original", body)
        self.assertEqual(msg["body"], body)
        self.assertEqual(msg["m.relates_to"]["m.in_reply_to"]["event_id"], "$original")
        self.assertEqual(msg["m.mentions"]["user_ids"], [self.member])
        self.assertEqual(msg["format"], "org.matrix.custom.html")
        self.assertEqual(msg["formatted_body"],
            '<a href="https://matrix.to/#/@telegram_1:example.org">@Test User</a>老師，您好！<br>'
            '<a href="https://example.org/?a=1&amp;b=2">https://example.org/?a=1&amp;b=2</a>')

    def test_named_mention_and_reply_share_a_single_target(self):
        msg = self.preview("--reply-to", "$event", "--mention", self.label, "Hello @Test User!")
        self.assertEqual(msg["m.mentions"]["user_ids"], [self.member])
        self.assertEqual(msg["formatted_body"].count("<a "), 1)
        msg = self.preview("--mention", self.label, "@Test User, thanks!")
        self.assertIn("https://matrix.to/#/" + self.member, msg["formatted_body"])

    def test_missing_name_leaves_plain_reply_alone(self):
        msg = self.preview("--reply-to", "$original", "Thank you!")
        self.assertEqual(msg["m.mentions"]["user_ids"], [self.member])
        self.assertNotIn("formatted_body", msg)
        self.assertNotIn("format", msg)

    def test_ignores_email_links_prefixes_and_ambiguous_names(self):
        users = {self.member: "Sam", "@other:example.org": "Sam"}
        for body in ("me@Sam", "https://example.org/@Sam", "@Sammy", "@@Sam"):
            self.assertIsNone(fish_say.linked_mentions(body, [self.member], users))
        self.assertIsNone(fish_say.linked_mentions("@Sam", list(users), users))
        self.assertIsNone(fish_say.linked_mentions("@Sam", [self.member], users))
        self.assertIn("href=", fish_say.linked_mentions(self.member, [self.member], users))

    def test_pasted_matrix_link_never_becomes_a_mention(self):
        body = "@Jane: Doe, see https://matrix.to/#/@other:example.org"
        linked = fish_say.linked_mentions(body, [self.member], {self.member: "Jane: Doe"})
        self.assertEqual(linked,
            '<a href="https://matrix.to/#/@telegram_1:example.org">@Jane: Doe</a>, see '
            'https://matrix.to/#/@other:example.org')

    def test_literal_matrix_ids_must_match_the_whole_target(self):
        uid = "@sam:example.org"
        for body in ("@sam:elsewhere.org", uid + ".uk", uid + ":8448", uid + "-extra"):
            self.assertIsNone(fish_say.linked_mentions(body, [uid], {uid: "sam"}))
        self.assertEqual(fish_say.linked_mentions(uid, [uid], {}),
            '<a href="https://matrix.to/#/@sam:example.org">@sam:example.org</a>')

    def test_only_link_resolved_targets_and_escape_all_text(self):
        users = {self.member: "A&B", "@b:example.org": "A&B Jr", "@c:example.org": "C"}
        linked = fish_say.linked_mentions("<x> @A&B Jr @C @A&B", list(users)[:2], users)
        self.assertEqual(linked,
            '&lt;x&gt; <a href="https://matrix.to/#/@b:example.org">@A&amp;B Jr</a> @C '
            '<a href="https://matrix.to/#/@telegram_1:example.org">@A&amp;B</a>')

    def test_longer_name_blocks_partial_mentions_even_for_a_single_recipient(self):
        users = {self.member: "Sam", "@b:example.org": "Sam Jr", "@c:example.org": "Sam Jr"}
        for recipients in ([self.member], list(users)):
            with self.subTest(recipients=recipients):
                self.assertIsNone(fish_say.linked_mentions("@Sam Jr", recipients, users))
                self.assertEqual(fish_say.linked_mentions("@Sam Jr and @Sam", recipients, users),
                    f'@Sam Jr and <a href="https://matrix.to/#/{self.member}">@Sam</a>')
        users.pop("@c:example.org")
        self.assertIsNone(fish_say.linked_mentions("@Sam Jr", [self.member], users))

    def test_mixed_case_url_schemes_keep_mentions_case_sensitive(self):
        users = {self.member: "Sam"}
        for scheme in ("HTTPS", "HtTp"):
            with self.subTest(scheme=scheme):
                pasted = f"{scheme}://MATRIX.TO/#/{self.member}"
                self.assertIsNone(fish_say.linked_mentions(pasted, [self.member], users))
                self.assertEqual(fish_say.linked_mentions(f"@Sam @sam {pasted}", [self.member], users),
                    f'<a href="https://matrix.to/#/{self.member}">@Sam</a> @sam {pasted}')
