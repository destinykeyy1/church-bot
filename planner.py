"""One persistent calendar per editor card. All editor times are fixed UTC+5."""

import calendar
import time
from datetime import datetime, timedelta, timezone

ZONE = timezone(timedelta(hours=5))
DAYS = "Пн Вт Ср Чт Пт Сб Вс".split()
MODES = {
    "dates",
    "hours",
    "minutes",
    "repeat",
    "days",
    "count",
    "review",
    "planned",
    "stopplan",
    "finished",
}
RULES = {
    "once": "Один раз",
    "daily": "Ежедневно",
    "week": "Еженедельно",
    "work": "По будням",
    "month": "Ежемесячно",
    "custom": "По дням недели",
}


def setup(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS plans(
      post INTEGER PRIMARY KEY, at INTEGER, rule TEXT DEFAULT 'once', mask INTEGER DEFAULT 0,
      anchor INTEGER, remaining INTEGER DEFAULT 1, active INTEGER DEFAULT 0,
      latest INTEGER, skipped INTEGER DEFAULT 0, stopped INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS occurrences(post INTEGER, at INTEGER, run INTEGER UNIQUE,
      PRIMARY KEY(post,at));
    CREATE TABLE IF NOT EXISTS alarms(name TEXT PRIMARY KEY, value TEXT);
    """)


def get(db, n):
    return db.execute("SELECT * FROM plans WHERE post=?", (n,)).fetchone()


def local(ts):
    return datetime.fromtimestamp(ts, ZONE)


def stamp(ts):
    return local(ts).strftime("%d.%m.%Y %H:%M")


def next_time(d, rule, mask, anchor):
    if rule == "once":
        return None
    if rule == "month":
        m = d.month % 12 + 1
        y = d.year + (m == 1)
        return d.replace(year=y, month=m, day=min(anchor, calendar.monthrange(y, m)[1]))
    if rule == "week":
        return d + timedelta(days=7)
    days = {"daily": 127, "work": 31}.get(rule, mask)
    for step in range(1, 8):
        candidate = d + timedelta(days=step)
        if days & (1 << candidate.weekday()):
            return candidate
    raise ValueError("Не выбраны дни")


WEEKLY = (
    "по понедельникам",
    "по вторникам",
    "по средам",
    "по четвергам",
    "по пятницам",
    "по субботам",
    "по воскресеньям",
)


def describe(p):
    rule = p["rule"]
    if rule == "week":
        return "Раз в неделю · " + WEEKLY[local(p["at"]).weekday()]
    if rule == "month":
        day = p["anchor"]
        return f"Раз в месяц · {day}-го числа" + (
            "\nЕсли такого числа нет, пост выйдет в последний день месяца."
            if day > 28
            else ""
        )
    if rule == "custom":
        return "Дни недели · " + ", ".join(
            d for i, d in enumerate(DAYS) if p["mask"] & (1 << i)
        )
    return RULES[rule]


def date_label(d):
    return f"{DAYS[d.weekday()]} {d:%d.%m.%Y в %H:%M}"


def preview(p, planned=False):
    d = local(p["at"])
    first = "Ближайшая публикация" if planned else "Первая публикация"
    if p["rule"] == "once":
        return "Один раз · " + date_label(d) + " (UTC+5)"
    left = p["remaining"]
    count = (
        ("Осталось публикаций" if planned else "Всего публикаций") + f" — {left}"
        if left
        else "До отмены"
    )
    lines = [describe(p), count, f"{first} (UTC+5)", date_label(d)]
    for i in range(1, min(4, left or 4)):
        d = next_time(d, p["rule"], p["mask"], p["anchor"])
        if i == 1:
            lines.append("Затем")
        lines.append(date_label(d))
    if left > 4:
        for i in range(4, left):
            d = next_time(d, p["rule"], p["mask"], p["anchor"])
        lines.append("Последняя · " + date_label(d))
    return "\n".join(lines)


def grid(items, width):
    return [items[i : i + width] for i in range(0, len(items), width)]


def panel(p, mode, key):
    d = local(p["at"])
    rows = []
    back = "back"
    if mode == "dates":
        title = "Выбери дату первой публикации · UTC+5"
        days = [d + timedelta(days=i) for i in range(14)]
        rows = grid(
            [
                key(f"{DAYS[x.weekday()]} {x:%d.%m.%Y}", f"date{i}")
                for i, x in enumerate(days)
            ],
            2,
        )
        rows.append([key("‹ 2 недели", "earlier"), key("2 недели ›", "later")])
    elif mode == "hours":
        title = f"{d:%d.%m.%Y} · выбери час"
        rows = grid([key(f"{i:02}:00", f"hour{i}") for i in range(24)], 4)
        back = "dates"
    elif mode == "minutes":
        title = f"{d:%d.%m} · выбери время"
        rows = grid([key(f"{d:%H}:{i:02}", f"min{i}") for i in range(0, 60, 5)], 3)
        back = "hours"
    elif mode == "repeat":
        title = (
            "Первая публикация · " + date_label(d) + " (UTC+5)\nКак часто повторять?"
        )
        rows = [
            [key("Один раз, без повторов", "once")],
            [key("Раз в неделю · " + WEEKLY[d.weekday()], "week")],
            [key(f"Раз в месяц · {d.day}-го числа", "month")],
            [key("Ежедневно", "daily"), key("По будням", "work")],
            [key("Выбрать дни недели", "custom")],
        ]
        back = "minutes"
    elif mode == "days":
        title = "Выбери дни недели"
        rows = grid(
            [
                key(("✓ " if p["mask"] & (1 << i) else "") + name, f"day{i}")
                for i, name in enumerate(DAYS)
            ],
            4,
        )
        rows.append([key("Готово", "selected")])
        back = "repeat"
    elif mode == "count":
        title = (
            describe(p)
            + "\nПервая публикация · "
            + date_label(d)
            + " (UTC+5)"
            + "\nСколько раз повторить после первой публикации?"
        )
        rows = grid(
            [key(f"+{i}", f"more{i}") for i in (1, 2, 3, 4, 5, 6, 7, 9, 11, 29)], 5
        )
        rows.append([key("Повторять до отмены", "unlimited")])
        back = "review" if p["remaining"] != 1 else "repeat"
    elif mode == "review":
        title = "Проверь расписание\n" + preview(p)
        rows = [[key("✅ Запланировать", "approve")]]
        if p["rule"] != "once":
            rows.append([key("Изменить число повторов", "count")])
        rows.append([key("Изменить дату и время", "dates")])
        back = "repeat"
    elif mode == "planned":
        title = "Запланировано\n" + preview(p, True)
        rows = [
            [key("Проверить статус публикации", "status")],
            [key("Отменить расписание", "stopplan")],
        ]
    elif mode == "stopplan":
        title = "Отменить будущие публикации?"
        rows = [[key("Да, отменить", "stop"), key("Назад", "planned")]]
    else:
        return "", [[key("Проверить статус публикации", "status")]]
    if mode not in ("planned", "stopplan"):
        rows.append(
            [key("Назад", back)]
            + ([key("К черновику", "back")] if back != "back" else [])
        )
    if mode in ("days", "stopplan"):
        title += f"\n{stamp(p['at'])} · UTC+5"
    return title, rows


def choose(db, c, action, change, status):
    n = c["post"]
    mode = c["mode"]
    now = time.time()
    today = local(now).replace(hour=0, minute=0, second=0, microsecond=0)
    if mode == "edit" and action == "schedule":
        db.execute(
            "INSERT OR REPLACE INTO plans(post,at) VALUES(?,?)",
            (n, int(today.timestamp())),
        )
        change(n, mode="dates", note="")
        return "Выбери дату первой публикации · UTC+5", False
    p = get(db, n)
    if mode not in MODES or not p:
        return "Кнопка устарела", False
    if action not in [b for row in panel(p, mode, lambda a, b: b)[1] for b in row]:
        return "Кнопка устарела", False
    d = local(p["at"])

    def setplan(**kw):
        db.execute(
            "UPDATE plans SET " + ",".join(k + "=?" for k in kw) + " WHERE post=?",
            (*kw.values(), n),
        )

    if action == "status":
        text = (
            f"Далее {stamp(p['at'])} UTC+5" if p["active"] else "Расписание завершено"
        )
        if p["skipped"]:
            text += f" · пропущено {p['skipped']}"
        if p["latest"]:
            text += "\n" + status(p["latest"])
        return text[:194], True
    if action == "stop":
        setplan(active=0, stopped=1)
        db.execute("UPDATE posts SET phase='edit' WHERE id=?", (n,))
        change(
            n,
            mode="edit",
            note="Расписание отменено. Уже начатые отправки продолжатся.",
        )
        return "Будущие отправки отменены", False
    if action == "approve":
        if d.timestamp() <= now:
            return "Время прошло. Выбери новую дату и время.", True
        if not c["caption"].strip():
            return "Добавь текст", True
        setplan(active=1)
        db.execute("UPDATE posts SET phase='planned' WHERE id=?", (n,))
        change(n, mode="planned", pos=0)
        return "Запланировано на " + stamp(p["at"]) + " UTC+5", False
    if action == "back":
        mode = "edit"
    elif action in ("earlier", "later", "dates"):
        d = (
            today
            if action == "dates"
            else max(today, d + timedelta(days=14 if action == "later" else -14))
        )
        mode = "dates"
    elif action.startswith("date"):
        d += timedelta(days=int(action[4:]))
        mode = "hours"
    elif action.startswith("hour") and action != "hours":
        d = d.replace(hour=int(action[4:]))
        mode = "minutes"
    elif action.startswith("min") and action != "minutes":
        d = d.replace(minute=int(action[3:]))
        mode = "repeat"
    elif action in RULES or action == "selected":
        rule = "custom" if action == "selected" else action
        mask = p["mask"]
        if action == "custom":
            setplan(mask=1 << d.weekday())
            mode = "days"
        else:
            if rule == "custom" and not mask:
                return "Выбери хотя бы один день", True
            if rule in ("work", "custom") and not (1 << d.weekday()) & (
                31 if rule == "work" else mask
            ):
                d = next_time(d, rule, mask, d.day)
            setplan(rule=rule, anchor=d.day, remaining=1 if rule == "once" else 0)
            mode = "review"
    elif action.startswith("day"):
        setplan(mask=p["mask"] ^ (1 << int(action[3:])))
    elif action.startswith("more") or action == "unlimited":
        setplan(remaining=0 if action == "unlimited" else 1 + int(action[4:]))
        mode = "review"
    else:
        mode = action
    setplan(at=int(d.timestamp()))
    change(n, mode=mode, note="")
    return "", False


def tick(db, change, now=None):
    now = time.time() if now is None else now
    for p in db.execute(
        "SELECT * FROM plans WHERE active=1 AND at<=? ORDER BY at", (now,)
    ).fetchall():
        n = p["post"]
        d = local(p["at"])
        left = p["remaining"]
        skipped = p["skipped"]
        last = p["latest"]
        # Skip obsolete slots after outages, never replay a backlog.
        while d and d.timestamp() <= now:
            when = int(d.timestamp())
            if now - when <= 3600:
                last = db.execute(
                    """INSERT INTO posts(caption,photos,phase)
                  SELECT caption,photos,'sent' FROM posts WHERE id=?""",
                    (n,),
                ).lastrowid
                db.execute("INSERT INTO occurrences VALUES(?,?,?)", (n, when, last))
                db.execute("INSERT INTO publish_jobs VALUES(?)", (last,))
            else:
                skipped += 1
            if left == 1:
                d = None
            else:
                if left:
                    left -= 1
                d = next_time(d, p["rule"], p["mask"], p["anchor"])
        db.execute(
            "UPDATE plans SET at=?,latest=?,active=?,remaining=?,skipped=? WHERE post=?",
            (int(d.timestamp()) if d else when, last, int(bool(d)), left, skipped, n),
        )
        change(n, mode="planned" if d else "finished", note="")
    db.commit()


def wait(db):
    at = db.execute("SELECT min(at) FROM plans WHERE active=1").fetchone()[0]
    return max(1, min(25, int(at - time.time()))) if at else 25
