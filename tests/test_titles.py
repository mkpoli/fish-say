import re
import unittest

import fish_allow
import fish_say
import fish_votes


class Titles(unittest.TestCase):
    def test_words_for_the_user_are_found(self):
        for text in ("等站主決定後才會上線", "站主要求改", "運営者が直接承認した", "運營者가 直接 承認했으므로", "运营者已同意", "管理者에게 傳했습니다", "本站長會回覆您。", "站主要確認後才會上線。", "站長期望明天上線。", "ウェブマスターに伝えました。", "サイトの主に伝えました", "주인장님께 전달했어요.", "Tôi đã báo cho người quản trị trang.", "The website administrator will decide.", "Your site-owner will decide.", "詳見https://example.org/。站主會決定。", "由站长决定", "請版主看一下", "管理員會處理", "已轉給管理網站的人", "サイト主が決めます", "サイトの主が決めるよ",
                     "管理人さんに伝えました", "オーナーが決めます", "운영자에게 전했어요", "관리자가 정해요", "사이트 주인이 정할 일이에요",
                     "do chủ trang quyết định", "The site owner decides.", "It is for the owner to decide.", "ask the webmaster",
                     "the owner of the site", "The site's owner will answer.", "the person who runs the sites", "the repository owner"):
            self.assertTrue(fish_say.find_runner_words(text), text)

    def test_quotations_and_other_meanings_pass(self):
        for text in ("您說的「站主決定」已經改好了", "> 站主什麼時候來？\n快了", "他寫道：“站长在吗”", 'A member wrote "ask the site owner".', "等殿下決定後才會上線",
                     "車站長椅", "網站主頁改好了", "본인이 관리하는 자료", "the owner of the manuscript", "copyright owners", "所有者不明的抄本",
                     "https://example.org/site-owner/webmaster", "本站長期開放", "這個站長達三公里", "出版主編", "網站主動推送通知。", "管理人才培訓已完成。", "サイトの主要機能を更新しました。", "サイトの主な機能", 'A member wrote "see https://example.org/" and "ask the site owner".', "A member wrote 'ask the site owner'.", "有人說「站主回覆「好」」。", "這一站主要收喃字"):
            self.assertEqual(fish_say.find_runner_words(text), [], text)

    def test_the_fixed_lines_do_not_use_them(self):
        def lines(value):
            if isinstance(value, str):
                yield value
            elif isinstance(value, dict):
                for part in value.values():
                    yield from lines(part)
        for module in (fish_allow, fish_votes):
            for name, value in vars(module).items():
                if re.fullmatch(r"_[A-Z_]+", name):
                    for line in lines(value):
                        self.assertEqual(fish_say.find_runner_words(line), [], f"{module.__name__}.{name}: {line}")
