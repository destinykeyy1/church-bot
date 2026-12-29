import os, sys, unittest, tempfile, shutil, itertools, json
from pathlib import Path
from unittest.mock import Mock, patch

box = tempfile.TemporaryDirectory()
root = Path(box.name)
for f in ("bot.py", "photos.py", "planner.py"):
    shutil.copy(Path(__file__).with_name(f), root)
sys.path.insert(0, str(root))
os.environ.update(
    TG_TOKEN="fake",
    BOT_DATA=str(root),
    ADMIN_ID="",
    TG_CHANNEL="@channel",
    EDITOR_ID="44",
    MAX_TOKEN="",
    VK_GROUP="244181585",
)
import bot

seq = itertools.count(100)
chat = {"type": "private", "id": 44}


def message(**fields):
    m = {"chat": chat, "from": chat, "message_id": next(seq), **fields}
    bot.dispatch(dict(update_id=next(seq), message=m))


def photo(name, **kw):
    message(photo=[{"file_id": name}], **kw)


def last():
    return bot.db.execute("SELECT max(id) FROM posts").fetchone()[0]


def press(n, action, rev=None, user=44):
    c = bot.card(n)
    q = {
        "id": str(next(seq)),
        "from": {"id": user},
        "message": {"chat": chat, "message_id": c["mid"]},
        "data": f"p:{n}:{rev or c['rev']}:{action}",
    }
    bot.dispatch(dict(update_id=next(seq), callback_query=q))
    bot.service()


def keyboard(n):
    return [
        b["callback_data"].split(":")[-1]
        for row in bot.view(bot.card(n))[2]["inline_keyboard"]
        for b in row
    ]


def flush():
    bot.db.execute("UPDATE cards SET due=0")
    bot.service()


class Tests(unittest.TestCase):
    def setUp(self):
        bot.tg = Mock(side_effect=lambda *a, **kw: {"message_id": next(seq)})
        bot.vk = Mock()
        bot.picture = Mock(return_value=("x", b"\xff\xd8\xffmock", "image/jpeg"))

    def cards(self):
        return [
            c
            for c in bot.tg.call_args_list
            if c.args[0].startswith("send") and c.kwargs["chat_id"] == 44
        ]

    def test_album(self):
        for i in [3, 1, 4, 2]:
            photo(
                str(i),
                message_id=i,
                media_group_id="album",
                caption="Встреча" if i == 1 else "",
            )
            bot.service()
        self.assertFalse(self.cards())
        flush()
        n = last()
        self.assertEqual(len(self.cards()), 1)
        self.assertEqual(json.loads(bot.card(n)["photos"]), list("1234"))
        press(n, "next")
        self.assertEqual(bot.card(n)["pos"], 1)
        press(n, "publish")
        self.assertFalse(bot.vk.called)
        rev = bot.card(n)["rev"]
        press(n, "yes")
        press(n, "yes", rev)
        self.assertEqual(keyboard(n), ["status"])
        self.assertIn("0 из 4", bot.status(n))
        with bot.queue.connect() as q:
            for i, f in enumerate("1234"):
                q.execute(
                    "UPDATE jobs SET result=? WHERE id=?",
                    (f"photo-1_{i}", bot.job_key(n, i, f)),
                )
        bot.service()
        press(n, "status")
        self.assertIn("опубликовано", bot.tg.call_args.kwargs["text"])
        self.assertEqual(len(self.cards()), 1)
        self.assertEqual(
            sum(c.args[0] == "sendMediaGroup" for c in bot.tg.call_args_list), 1
        )
        bot.vk.assert_called_once_with(
            "wall.post",
            owner_id=-244181585,
            from_group=1,
            message="Встреча",
            attachments="photo-1_0,photo-1_1,photo-1_2,photo-1_3",
        )

    def test_edits(self):
        message(text="Первый")
        n = last()
        photo("second", caption="Второй")
        bot.service()
        mid = bot.card(n)["mid"]
        self.assertEqual(len(self.cards()), 2)
        press(n, "text")
        message(text="Исправление")
        bot.service()
        press(n, "add")
        photo("a", media_group_id="extra")
        photo("b", media_group_id="extra")
        flush()
        press(n, "remove")
        press(n, "replace")
        photo("final")
        bot.service()
        self.assertEqual(bot.card(n)["mid"], mid)
        self.assertEqual(bot.card(n)["caption"], "Исправление")
        self.assertEqual(json.loads(bot.card(n)["photos"]), ["final"])
        self.assertEqual(bot.card(n + 1)["caption"], "Второй")
        self.assertEqual(len(self.cards()), 2)

    def test_cancel(self):
        photo("img")
        bot.service()
        n = last()
        self.assertNotIn("publish", keyboard(n))
        press(n, "discard")
        press(n, "drop")
        self.assertEqual(bot.card(n)["phase"], "cancelled")
        self.assertEqual(bot.tg.call_args.args[0], "deleteMessage")

    def test_stale(self):
        message(text="Пост")
        bot.service()
        n = last()
        press(n, "publish")
        rev = bot.card(n)["rev"]
        press(n, "yes", user=999)
        press(n, "back")
        press(n, "yes", rev)
        self.assertFalse(bot.vk.called)
        press(n, "publish")
        press(n, "yes")
        press(n, "status")
        self.assertEqual(len(self.cards()), 1)
        bot.vk.assert_called_once()

    def test_long(self):
        photo("test", caption="я" * 1024)
        bot.service()
        n = last()
        self.assertEqual(len(bot.view(bot.card(n))[0]), 1024)
        press(n, "publish")
        self.assertIn("yes", keyboard(n))
        press(n, "back")
        press(n, "text")
        message(text="😀" * 513)
        bot.service()
        self.assertEqual(bot.card(n)["mode"], "text")
        press(n, "back")

    def test_restart(self):
        message(text="До перезапуска")
        bot.service()
        n = last()
        mid = bot.card(n)["mid"]
        press(n, "add")
        photo("pic")
        bot.service()
        self.assertEqual(bot.tg.call_args.args[0], "editMessageMedia")
        bot.db.close()
        import sqlite3

        bot.db = sqlite3.connect(root / "drafts.sqlite")
        bot.db.row_factory = sqlite3.Row
        press(n, "text")
        self.assertEqual(bot.tg.call_args.args[0], "editMessageCaption")
        self.assertEqual(bot.card(n)["mid"], mid)
        message(text="После перезапуска")
        bot.service()
        self.assertEqual(bot.card(n)["caption"], "После перезапуска")
        self.assertEqual(len(self.cards()), 1)

    def plan(self, rule="once", extra=()):
        message(text="Встреча в церкви")
        n = last()
        bot.service()
        for a in ("schedule", "date1", "hour9", "min15", rule, *extra, "approve"):
            self.assertIn(a, keyboard(n))
            press(n, a)
        p = bot.planner.get(bot.db, n)
        self.assertTrue(p["active"])
        self.assertFalse(bot.vk.called)
        return n, p["at"]

    def test_calendar(self):
        n, at = self.plan()
        self.assertIn("09:15", bot.planner.stamp(at))
        bot.planner.tick(bot.db, bot.change, at)
        bot.planner.tick(bot.db, bot.change, at)
        bot.service()
        self.assertEqual(keyboard(n), ["status"])
        self.assertEqual(len(self.cards()), 1)
        self.assertEqual(bot.vk.call_count, 1)
        press(n, "status")
        self.assertIn("опубликовано", bot.tg.call_args.kwargs["text"])

    def test_days(self):
        n, at = self.plan("custom", ("day0", "day1", "selected", "times2"))
        bot.planner.tick(bot.db, bot.change, at)
        bot.service()
        p = bot.planner.get(bot.db, n)
        self.assertTrue(p["mask"] & (1 << bot.planner.local(p["at"]).weekday()))
        self.assertGreater(p["at"], at)
        bot.planner.tick(bot.db, bot.change, p["at"])
        bot.service()
        self.assertEqual(bot.vk.call_count, 2)
        self.assertEqual(keyboard(n), ["status"])
        self.assertEqual(len(self.cards()), 1)

    def test_stop(self):
        n, at = self.plan("daily", ("times0",))
        press(n, "stopplan")
        press(n, "stop")
        bot.planner.tick(bot.db, bot.change, at + 86400)
        bot.service()
        self.assertFalse(bot.vk.called)
        self.assertIn("schedule", keyboard(n))

    def test_outage(self):
        n, at = self.plan("daily", ("times4",))
        bot.planner.tick(bot.db, bot.change, at + 3 * 86400)
        bot.service()
        self.assertEqual(bot.planner.get(bot.db, n)["skipped"], 3)
        self.assertEqual(bot.vk.call_count, 1)

    def test_month(self):
        d = bot.planner.datetime(2028, 1, 31, 9, tzinfo=bot.planner.ZONE)
        feb = bot.planner.next_time(d, "month", 0, 31)
        self.assertEqual(feb.day, 29)
        self.assertEqual(bot.planner.next_time(feb, "month", 0, 31).day, 31)
        self.assertEqual(bot.planner.next_time(d, "week", 0, 31).weekday(), d.weekday())

    def test_watch(self):
        with (
            patch.object(bot, "ADMIN", 99),
            patch.object(bot, "next_check", 0),
            patch.object(bot, "boot", 0),
        ):
            bot.queue.bridge_state("Ошибка VK 5")
            bot.watch()
            bot.next_check = 0
            bot.watch()
            self.assertEqual(bot.tg.call_count, 1)
            bot.queue.bridge_state("")
            bot.next_check = 0
            bot.watch()
            self.assertEqual(bot.tg.call_count, 2)
