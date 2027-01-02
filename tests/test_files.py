"""Documents that a post carries: which are taken, which are refused, and how they are sent."""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fish_files
import fish_say

PDF = b"%PDF-1.7\n1 0 obj << /Type /Catalog >> endobj\ntrailer << /Root 1 0 R >>\nstartxref\n9\n%%EOF\n"
HOME = "/ho" + "me/somebody/list"


def workbook(**more: str) -> bytes:
    parts = {"[Content_Types].xml": "<Types/>", "xl/workbook.xml": "<workbook/>", "xl/worksheets/sheet1.xml": "<c>⿰口維</c>"}
    parts |= {name.replace("__", "/"): text for name, text in more.items()}
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as book:
        for name, text in parts.items():
            book.writestr(name, text)
    return out.getvalue()


def packed(head: bytes, content: bytes) -> bytes:
    """A PDF with one compressed stream."""
    data = zlib.compress(content)
    return PDF.replace(b"trailer", b"2 0 obj << %s /Filter /FlateDecode /Length %d >>\nstream\n%s\nendstream endobj\ntrailer" % (head, len(data), data))


class Folder(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def put(self, name: str, data: bytes) -> Path:
        path = self.folder / name
        path.write_bytes(data)
        return path


class DocumentTests(Folder):
    def refused(self, name: str, data: bytes) -> str:
        with self.assertRaises(fish_files.FileError) as caught:
            fish_files.read_document(self.put(name, data))
        return str(caught.exception)

    def test_plain_documents_are_taken(self) -> None:
        for name, data in (("度量衡用字.xlsx", workbook()), ("a.csv", "字,頁\n粁,31\n".encode("utf-8-sig")), ("a.PDF", PDF), ("a.txt", "一\t二\r\n".encode()),
                           ("b.xlsx", workbook(**{"xl/printerSettings/printerSettings1.bin": "x"}))):
            document = fish_files.read_document(self.put(name, data))
            self.assertEqual((document.name, document.size, document.data), (name, len(data), data))

    def test_other_kinds_and_wrong_names_are_refused(self) -> None:
        for name in ("a.xlsm", "a.exe", "a.zip", "a.html", "a.svg", "a.docx", "a", "a.png"):
            self.assertIn("only .csv, .pdf, .txt, .xlsx", self.refused(name, workbook()))
        self.assertIn("no Excel workbook", self.refused("a.xlsx", zipped := self.other_zip()))
        self.assertIn("cannot be read", self.refused("a.xlsx", b"MZ\x90"))
        self.assertIn("no complete PDF", self.refused("a.pdf", zipped))
        self.assertIn("no complete PDF", self.refused("a.pdf", PDF[:-8]))
        self.assertIn("no UTF-8", self.refused("a.csv", "字".encode("big5")))
        self.assertIn("UTF-16", self.refused("a.txt", "字".encode("utf-16")))
        self.assertIn("control", self.refused("a.txt", b"\x7fELF\x01\x00"))
        self.assertIn("empty", self.refused("a.txt", b""))
        self.assertIn("shorter name", self.refused(".env.txt", b"x"))
        self.assertIn("shorter name", self.refused("a\u202e.txt", b"x"))

    def other_zip(self) -> bytes:
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as book:
            book.writestr("run.sh", "echo")
        return out.getvalue()

    def test_what_runs_or_hides_something_is_refused(self) -> None:
        for part in ("xl/vbaProject.bin", "xl/embeddings/a.docx", "xl/activeX/activeX1.xml", "xl/externalLinks/externalLink1.xml", "xl/connections.xml", "a.exe"):
            self.assertIn("no plain table", self.refused("a.xlsx", workbook(**{part: "x"})))
        for active in (b"/JavaScript", b"/Java#53cript", b"/Launch", b"/EmbeddedFiles", b"/Encrypt"):
            self.assertIn("no plain document", self.refused("a.pdf", PDF.replace(b"/Type", active + b" 2 0 R /Type")))
        with mock.patch.object(fish_files, "MAX_UNPACKED", 20):
            self.assertIn("too much", self.refused("a.xlsx", workbook()))

    def test_what_a_file_hides_is_found(self) -> None:
        self.assertIn("/JavaScript", self.refused("a.pdf", packed(b"/Type /ObjStm", b"3 0 << /S /JavaScript >>")))
        self.assertIn("computer", self.refused("a.pdf", packed(b"", HOME.encode() + b"/x")))
        fish_files.read_document(self.put("b.pdf", packed(b"", b"(The /JavaScript entry is described here.) Tj")))
        rels = '<R><Relationship Type="http://example.org/relationships/externalLink" Target="links/book1.xml"/></R>'
        self.assertIn("externalLink", self.refused("a.xlsx", workbook(**{"xl/_rels/workbook.xml.rels": rels})))
        self.assertIn("calls something", self.refused("a.xlsx", workbook(**{"xl/worksheets/sheet2.xml": '<f>WEBSERVICE("https://example.org")</f>'})))
        self.assertIn("entities", self.refused("a.xlsx", workbook(**{"xl/styles.xml": "<!DOCTYPE a>"})))
        spelled = "".join(f"&#{ord(char)};" for char in HOME)
        self.assertIn("computer", self.refused("a.xlsx", workbook(**{"xl/sharedStrings.xml": f"<t>{spelled}</t>"})))
        self.assertIn("computer", self.refused("a.xlsx", workbook(**{"xl/sharedStrings.xml": f"<t>{HOME[:4]}</t><t>{HOME[4:]}</t>"})))
        for cell in ('"=WEBSERVICE(""https://example.org"")"', "=cmd|' /C calc'!A0", "字;+SUM(1)"):
            self.assertIn("formula", self.refused("a.csv", cell.encode()))
        fish_files.read_document(self.put("c.csv", "-5,+3,=,＝,⿰木目 (上),- 見(下)\n".encode()))

    def test_a_shell_of_a_document_is_refused(self) -> None:
        self.assertIn("no complete PDF", self.refused("a.pdf", b"%PDF-1.7\nthis is not a PDF\n%%EOF\n"))
        self.assertIn("damaged", self.refused("a.xlsx", workbook(**{"xl/workbook.xml": "not XML"})))

    def test_private_details_are_refused(self) -> None:
        for text in ("/mnt/c/Users/x", "/root/.ssh/id", "見~/.config/x", "~/list.csv"):
            self.assertIn("computer", self.refused("a.txt", text.encode()))
        for text in ("@alice:matrix.example.org", "@telegram_alice_smith:example.org"):
            self.assertIn("chat member", self.refused("a.txt", text.encode()))
        self.assertIn("computer (in docProps/app.xml)", self.refused("a.xlsx", workbook(**{"docProps/app.xml": HOME})))
        self.assertIn("computer", self.refused("a.csv", rb"C:\Users\somebody\x"))
        self.assertIn("computer", self.refused("a.pdf", PDF.replace(b"/Type", b"/Title (" + HOME.encode() + b") /Type")))
        self.assertIn("key or a token", self.refused("a.txt", b"ghp_" + b"a" * 36))
        self.assertIn("chat member", self.refused("a.txt", b"@qq_abc123:example.org"))
        fish_files.read_document(self.put("b.txt", b"https://example.org/home/page/ @alice"))

    def test_size_links_and_pipes(self) -> None:
        with mock.patch.object(fish_files, "MAX_BYTES", 3):
            self.assertIn("larger than", self.refused("a.txt", b"abcd"))
            fish_files.read_document(self.put("b.txt", b"abc"))
        (self.folder / "link.txt").symlink_to(self.put("c.txt", b"x"))
        os.mkfifo(self.folder / "pipe.txt")
        (self.folder / "dir.txt").mkdir()
        for name, why in (("link.txt", "a link"), ("pipe.txt", "no file"), ("dir.txt", "no file"), ("missing.txt", "No such file")):
            with self.assertRaisesRegex(fish_files.FileError, why):
                fish_files.read_document(self.folder / name)


class SendTests(Folder):
    def send(self, *argv: str) -> tuple[str, list[dict], list[tuple]]:
        config = self.put("config.toml", b'[matrix]\nhomeserver = "https://matrix.example.org"\ntoken = "x"\n'
                          b'[guardrails]\nexclude_text = "hidden-project"\n[model_emoji]\nenabled = false\n')
        sent, uploads = [], []

        def api(client, method, path, body=None, **_):
            if method == "PUT":
                sent.append(body)
                return {"event_id": f"${len(sent)}"}
            return {"sender": "@someone:example.org"}

        def upload(client, name, mime, raw):
            uploads.append((name, mime, raw))
            return "mxc://example.org/1"

        with (mock.patch.object(fish_say.MatrixClient, "resolve_room", return_value="!r:example.org"), mock.patch.object(fish_say.MatrixClient, "api", api),
              mock.patch.object(fish_say.MatrixClient, "room_members", return_value={}), mock.patch.object(fish_say.MatrixClient, "upload", upload),
              mock.patch.object(sys, "stdin", io.StringIO()), contextlib.redirect_stdout(io.StringIO()) as out):
            try:
                fish_say.main(["--config", str(config), "send", "zh", "--no-notify", *argv])
            except SystemExit as error:
                return str(error.code), sent, uploads
        return out.getvalue(), sent, uploads

    def test_a_file_goes_after_the_text_with_name_and_size(self) -> None:
        data = workbook()
        _, (text, file), uploads = self.send("--reply-to", "$ask", "--file", str(self.put("度量衡用字.xlsx", data)), "表格在這裡。")
        self.assertEqual(uploads, [("度量衡用字.xlsx", fish_files.KINDS[".xlsx"], data)])
        self.assertEqual(file, {"msgtype": "m.file", "body": "度量衡用字.xlsx", "filename": "度量衡用字.xlsx", "url": "mxc://example.org/1",
                                "info": {"mimetype": fish_files.KINDS[".xlsx"], "size": len(data)}})
        self.assertEqual(text["m.relates_to"], {"m.in_reply_to": {"event_id": "$ask"}})

    def test_a_file_alone_carries_the_reply(self) -> None:
        _, sent, _ = self.send("--reply-to", "$ask", "--file", str(self.put("a.txt", b"x")), "--file", str(self.put("b.csv", b"x")))
        self.assertEqual(["m.relates_to" in payload for payload in sent], [True, False])

    def test_dry_run_sends_and_uploads_nothing(self) -> None:
        shown, sent, uploads = self.send("--dry-run", "--file", str(self.put("a.txt", b"abc")), "x")
        self.assertEqual((sent, uploads), ([], []))
        self.assertEqual(json.loads(shown)["payloads"][1]["info"], {"mimetype": "text/plain", "size": 3})

    def test_one_bad_file_stops_the_whole_post_also_with_force(self) -> None:
        good, bad = str(self.put("a.txt", b"abc")), str(self.put("b.xlsx", b"MZ"))
        said, sent, uploads = self.send("--force", "--file", good, "--file", bad, "x")
        self.assertIn("not sent: b.xlsx", said)
        self.assertEqual((sent, uploads), ([], []))


class BrokenOffTests(Folder):
    """A server that posts one message for each transaction ID, and whose answer can get lost."""

    def setUp(self) -> None:
        super().setUp()
        self.posted: dict[str, dict] = {}
        self.lost: set[int] = set()
        self.calls = self.uploads = 0
        state = mock.patch.dict("os.environ", {"FISH_SAY_STATE": str(self.folder / "state")})
        state.start()
        self.addCleanup(state.stop)

    def send(self, *argv: str) -> str:
        config = self.put("config.toml", b'[matrix]\nhomeserver = "https://matrix.example.org"\ntoken = "x"\n[model_emoji]\nenabled = false\n')

        def api(client, method, path, body=None, **_):
            self.assertEqual(method, "PUT")
            self.calls += 1
            txn = path.rpartition("/")[2]
            self.posted.setdefault(txn, body)
            if self.calls in self.lost:
                raise TimeoutError("timed out")
            return {"event_id": f"${list(self.posted).index(txn)}"}

        def upload(client, name, mime, raw):
            self.uploads += 1
            return f"mxc://example.org/{self.uploads}"

        with (mock.patch.object(fish_say.MatrixClient, "resolve_room", return_value="!r:example.org"), mock.patch.object(fish_say.MatrixClient, "api", api),
              mock.patch.object(fish_say.MatrixClient, "upload", upload), mock.patch.object(sys, "stdin", io.StringIO()),
              contextlib.redirect_stdout(io.StringIO()) as out):
            try:
                fish_say.main(["--config", str(config), "send", "zh", "--no-notify", *argv])
            except SystemExit as error:
                return str(error.code)
        return out.getvalue()

    def bodies(self) -> list[str]:
        return [body["body"] for body in self.posted.values()]

    def test_a_second_run_after_a_lost_answer_posts_nothing_twice(self) -> None:
        argv = ["--file", str(self.put("a.txt", b"abc")), "新頁已上線"]
        self.lost = {1}
        self.assertIn("Run the same command again", self.send(*argv))
        self.assertEqual(self.bodies(), ["新頁已上線"])
        self.assertIn("$0", self.send(*argv))
        self.assertEqual(self.bodies(), ["新頁已上線", "a.txt"])

    def test_the_text_is_not_posted_again_when_only_the_file_failed(self) -> None:
        argv = ["--file", str(self.put("a.txt", b"abc")), "x"]
        self.lost = {2}
        self.send(*argv)
        self.send(*argv)
        self.assertEqual(self.bodies(), ["x", "a.txt"])

    def test_the_same_words_after_a_finished_send_are_a_new_post(self) -> None:
        self.send("x")
        self.send("x")
        self.assertEqual(self.bodies(), ["x", "x"])

    def test_a_changed_file_and_a_late_second_run_are_new(self) -> None:
        self.lost = {1, 2}
        self.send("--file", str(self.put("a.txt", b"abc")))
        self.send("--file", str(self.put("a.txt", b"abd")))
        self.assertEqual(self.bodies(), ["a.txt", "a.txt"])
        now = fish_say.fish_replies.now_ms()
        with mock.patch.object(fish_say.fish_replies, "now_ms", return_value=now + 1_260_000):
            self.send("--file", str(self.put("a.txt", b"abd")))
        self.assertEqual(len(self.posted), 3)

    def test_two_equal_files_in_one_post_both_go(self) -> None:
        path = str(self.put("a.txt", b"abc"))
        self.send("--file", path, "--file", path)
        self.assertEqual(self.bodies(), ["a.txt", "a.txt"])

    def test_it_sends_when_the_record_cannot_be_kept(self) -> None:
        with mock.patch.object(fish_say.fish_replies, "Store", side_effect=OSError("full")):
            self.send("x")
            self.lost = {2}
            self.assertIn("Look in the room", self.send("y"))
        self.assertEqual(self.bodies(), ["x", "y"])


if __name__ == "__main__":
    unittest.main()
