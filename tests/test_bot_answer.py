"""A post that answers what the chat bot has answered: held until its answer has been read."""

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fish_replies
import fish_say

OWN = "@fish:example.org"


def said(event_id: str, body: str, to: str = "$ask", sender: str = OWN, **more: object) -> dict:
    return {"type": "m.room.message", "event_id": event_id, "sender": sender,
            "content": {"body": body, "m.relates_to": {"m.in_reply_to": {"event_id": to}}, **more}}


class BotAnswerTests(unittest.TestCase):
    def send(self, chunk: list[dict], *argv: str, fails: bool = False) -> tuple[str, list[dict]]:
        sent: list[dict] = []

        def api(client, method, path, body=None, **_):
            if method == "PUT":
                sent.append(body)
                return {"event_id": "$new"}
            if "/context/" in path:
                if fails:
                    raise TimeoutError
                return {"end": "a"}
            if "/messages?" in path:
                return {"chunk": chunk, "end": "b"} if "from=a" in path else {"chunk": []}  # The last page has no end.
            return {"sender": "@someone:example.org"}

        with (tempfile.TemporaryDirectory() as folder, mock.patch.object(fish_say.MatrixClient, "resolve_room", return_value="!r:example.org"),
              mock.patch.object(fish_say.MatrixClient, "api", api), mock.patch.object(fish_say.MatrixClient, "room_members", return_value={}),
              mock.patch.object(sys, "stdin", io.StringIO()), contextlib.redirect_stdout(io.StringIO()) as out):
            config = Path(folder) / "config.toml"
            config.write_text(f'[matrix]\nhomeserver = "https://matrix.example.org"\ntoken = "x"\nbot_user_id = "{OWN}"\n[model_emoji]\nenabled = false\n')
            try:
                fish_say.main(["--config", str(config), "send", "zh", "--no-notify", *argv])
            except SystemExit as error:
                return str(error.code), sent
        return out.getvalue(), sent

    def test_the_evening_of_27_december(self) -> None:
        """「順」 was answered by the bot at 19:12, and a tab said at 19:17 that it was looking into it."""
        done = said("$hers", "对上了：避讳字形从「未编码」改成了 U+2944E")
        told, sent = self.send([done], "--reply-to", "$ask", "收到，正在对U+2944E")
        self.assertEqual(sent, [])
        self.assertIn("改成了 U+2944E", told)
        self.assertIn("--bot-answer-seen '$hers'", told)
        told, sent = self.send([done], "--reply-to", "$ask", "--force", "收到，正在对U+2944E")
        self.assertEqual(sent, [])
        _, sent = self.send([done], "--reply-to", "$ask", "--bot-answer-seen", "$hers", "另一形也查到了")
        self.assertEqual(len(sent), 1)

    def test_a_newer_answer_has_to_be_read_too(self) -> None:
        told, sent = self.send([said("$one", "a"), said("$two", "b")], "--reply-to", "$ask", "--bot-answer-seen", "$one", "x")
        self.assertEqual(sent, [])
        self.assertIn("$two", told)

    def test_other_posts_do_not_hold_it(self) -> None:
        others = [said("$1", "a post of a tab", **{fish_replies.RELAY_KEY: True}), said("$6", "等負責的夥伴答覆您", **{fish_say.PLACEHOLDER_KEY: True}), said("$2", "somebody else", sender="@a:example.org"),
                  said("$3", "another question", to="$other"), said("$4", "* edited", **{"m.new_content": {"body": "edited"}}),
                  {"type": "m.room.message", "event_id": "$5", "sender": OWN, "content": {"body": "no reply"}}]
        _, sent = self.send(others, "--reply-to", "$ask", "x")
        self.assertEqual(len(sent), 1)

    def test_a_room_that_cannot_be_read_does_not_stop_a_post(self) -> None:
        _, sent = self.send([], "--reply-to", "$ask", "x", fails=True)
        self.assertEqual(len(sent), 1)

    def test_a_post_that_is_no_reply_is_not_held(self) -> None:
        _, sent = self.send([said("$hers", "a")], "x")
        self.assertEqual(len(sent), 1)


if __name__ == "__main__":
    unittest.main()
