"""Single-editor polling demo. Run one instance per bot token."""

import planner
import hashlib
import photos as queue
import json
import os
import re
import sqlite3
import time
from pathlib import Path

import requests
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
TOKEN = os.environ["TG_TOKEN"]
EDITOR = int(os.getenv("EDITOR_ID") or 0)
TG = f"https://api.telegram.org/bot{TOKEN}/"
MAX = "https://platform-api2.max.ru"
db = sqlite3.connect(queue.DB.with_name("drafts.sqlite"))
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS posts (
 id INTEGER PRIMARY KEY, caption TEXT DEFAULT '', photos TEXT DEFAULT '[]',
 phase TEXT DEFAULT 'edit');
CREATE TABLE IF NOT EXISTS deliveries (
 post INTEGER, target TEXT, status TEXT, PRIMARY KEY(post,target));
CREATE TABLE IF NOT EXISTS cursor_state (offset INTEGER);
INSERT INTO cursor_state SELECT 0 WHERE NOT EXISTS (SELECT 1 FROM cursor_state);
UPDATE deliveries SET status='проверить вручную' WHERE status='отправляется';
""")
TARGETS = ("Telegram", "VK")
if os.getenv("MAX_TOKEN") and os.getenv("MAX_CHANNEL"):
    TARGETS += ("MAX",)


class Rejected(Exception):
    pass


telegram_http = requests.Session()


def call(url, **kwargs):
    send = telegram_http.post if url.startswith(TG) else requests.post
    try:
        response = send(url, timeout=(10, 55), **kwargs)
    except requests.exceptions.ProxyError as exc:
        code = re.search(r"Tunnel connection failed: (\d{3})", str(exc))
        method = url[len(TG):] if url.startswith(TG) else "API"
        print(method, "ProxyError", "CONNECT=" + code[1] if code else "", flush=True)
        raise
    if url.startswith(TG) and response.status_code >= 400:
        hint = {401:"проверь TG_TOKEN", 409:"конфликт получения обновлений, проверь второй процесс или webhook",403:"запрос запрещён",429:"слишком много запросов"}.get(response.status_code,"")
        print(url[len(TG):], "HTTP", response.status_code, hint, flush=True)
    if 400 <= response.status_code < 500:
        reason = f"HTTP {response.status_code}"
        if url.startswith(TG):
            try:
                description = response.json().get("description")
            except ValueError:
                description = None
            if description:
                reason += f" — {description}"
        raise Rejected(reason)
    response.raise_for_status()
    return response.json()


def tg(method, **params):
    result = call(TG + method, json=params)
    if not result["ok"]:
        raise Rejected("Telegram API")
    return result["result"]


def vk(method, **params):
    result = call(
        "https://api.vk.com/method/" + method,
        data={**params, "access_token": os.environ["VK_TOKEN"], "v": "5.199"},
    )
    if "error" in result:
        raise Rejected(f"VK {result['error']['error_code']}")
    return result["response"]


def read_tg_photo(stage, request):
    for attempt in range(3):
        try:
            return request()
        except requests.RequestException as exc:
            code = re.search(r"Tunnel connection failed: (\d{3})", str(exc))
            reason = type(exc).__name__
            if code:
                reason += " CONNECT=" + code[1]
            if exc.response is not None:
                reason += f" HTTP {exc.response.status_code}"
            detail = f"TG {stage} — {reason}"
            print(detail, f"попытка {attempt+1}/3", flush=True)
            if (attempt==2 or (code and code[1] in ("403","407"))
                    or (exc.response is not None and exc.response.status_code < 500)
                    or isinstance(exc, requests.exceptions.SSLError)):
                raise Rejected(detail) from None
            time.sleep(2**attempt)


def picture(file_id):
    path = read_tg_photo("getFile", lambda: tg("getFile", file_id=file_id))["file_path"]

    def download():
        response = telegram_http.get(
            f"https://api.telegram.org/file/bot{TOKEN}/{path}",
            timeout=(8, 40), allow_redirects=False,
        )
        response.raise_for_status()
        if response.status_code != 200:
            raise Rejected(f"TG JPEG HTTP {response.status_code}")
        return response.content

    return ("photo.jpg", read_tg_photo("JPEG", download), "image/jpeg")


def telegram_post(chat, caption, photos):
    if not photos:
        return tg("sendMessage", chat_id=chat, text=caption)
    if len(photos) == 1:
        return tg("sendPhoto", chat_id=chat, photo=photos[0], caption=caption)
    media = [{"type": "photo", "media": photo} for photo in photos]
    media[0]["caption"] = caption
    return tg("sendMediaGroup", chat_id=chat, media=media)


class Waiting(Exception):
    pass


PENDING = "ожидает фото из ВК"


def job_key(number, index, file_id):
    return (
        f"{queue.GROUP}:{number}:{index}:"
        + hashlib.sha256(file_id.encode()).hexdigest()
    )


def vk_refs(number, photos, retry=False):
    refs = []
    for index, file_id in enumerate(photos):
        key = job_key(number, index, file_id)
        if not queue.exists(key):
            queue.enqueue(key, picture(file_id)[1])
        elif retry:
            queue.retry(key)
        try:
            refs.append(queue.result(key))
        except RuntimeError as err:
            raise Rejected(f"фото {index + 1} — {err}") from err
    if None in refs:
        raise Waiting()
    return refs


def prepare(target, caption, photos, number, retry):
    if target == "Telegram":
        chat = os.environ["TG_CHANNEL"]
        return lambda: telegram_post(chat, caption, photos)
    attachments = []
    if target == "MAX":
        headers = {"Authorization": os.environ["MAX_TOKEN"]}
        channel = os.environ["MAX_CHANNEL"]
        for photo in photos:
            url = call(MAX + "/uploads", headers=headers, params={"type": "image"})[
                "url"
            ]
            uploaded = call(url, files={"data": picture(photo)})
            attachments.append({"type": "image", "payload": uploaded})
        return lambda: call(
            MAX + "/messages",
            headers=headers,
            params={"chat_id": channel},
            json={"text": caption, "attachments": attachments},
        )
    group = queue.GROUP
    attachments = vk_refs(number, photos, retry)
    return lambda: vk(
        "wall.post",
        owner_id=-group,
        from_group=1,
        message=caption,
        attachments=",".join(attachments),
    )


def deliver(post, resume=False, only=None):
    for target in ("VK",) if resume else ((only,) if only else TARGETS):
        row = db.execute(
            "SELECT status FROM deliveries WHERE post=? AND target=?",
            (post["id"], target),
        ).fetchone()
        if row and row[0] != PENDING and not row[0].startswith("ошибка"):
            continue
        sending = False
        try:
            send = prepare(
                target,
                post["caption"],
                json.loads(post["photos"]),
                post["id"],
                not resume,
            )
            db.execute(
                "INSERT OR REPLACE INTO deliveries VALUES (?,?,?)",
                (post["id"], target, "отправляется"),
            )
            db.commit()
            sending = True
            send()
            status = "опубликовано"
        except Waiting:
            status = PENDING
        except Rejected as exc:
            status = f"ошибка ({exc})"
        except Exception as exc:
            status = (
                "проверить вручную"
                if sending
                else f"ошибка подготовки ({type(exc).__name__})"
            )
        db.execute(
            "INSERT OR REPLACE INTO deliveries VALUES (?,?,?)",
            (post["id"], target, status),
        )
        db.commit()
    return "\n".join(
        f"{r[0]} — {r[1]}"
        for r in db.execute(
            "SELECT target,status FROM deliveries WHERE post=?", (post["id"],)
        )
    )


# The editor owns one Telegram message per post. Keep existing posts and deliveries.
db.executescript("""
CREATE TABLE IF NOT EXISTS cards (
 post INTEGER PRIMARY KEY, mid INTEGER UNIQUE, pos INTEGER DEFAULT 0,
 mode TEXT DEFAULT 'edit', rev INTEGER DEFAULT 1, due REAL DEFAULT 0,
 note TEXT DEFAULT '', album TEXT, dirty INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS album_items (
 album TEXT, mid INTEGER, post INTEGER, file TEXT, caption TEXT,
 PRIMARY KEY(album,mid));
CREATE TABLE IF NOT EXISTS card_media(post INTEGER PRIMARY KEY, file TEXT);
CREATE TABLE IF NOT EXISTS publish_jobs(post INTEGER PRIMARY KEY);
""")


planner.setup(db)


def card(n):
    return db.execute(
        "SELECT posts.*,cards.* FROM posts JOIN cards ON post=id WHERE id=?", (n,)
    ).fetchone()


def change(n, **fields):
    names = ",".join(k + "=?" for k in fields)
    db.execute(
        f"UPDATE cards SET {names},rev=rev+1,dirty=1 WHERE post=?",
        (*fields.values(), n),
    )


def units(s):
    return len(s.encode("utf-16-le")) // 2


def status(n, full=False):
    row = db.execute(
        "SELECT photos FROM posts WHERE id=? AND phase='sent'", (n,)
    ).fetchone()
    if not row:
        return "Запись не найдена"
    states = dict(db.execute("SELECT target,status FROM deliveries WHERE post=?", (n,)))
    lines = [f"Публикация №{n}"]
    for name in TARGETS:
        value = states.get(name, "в очереди")
        if name == "VK" and value == PENDING:
            files = json.loads(row[0])
            with queue.connect() as q:
                count = sum(
                    q.execute(
                        "SELECT 1 FROM jobs WHERE id=? AND result IS NOT NULL",
                        (job_key(n, i, f),),
                    ).fetchone()
                    is not None
                    for i, f in enumerate(files)
                )
            value = f"готово фото {count} из {len(files)}"
        if name == "VK" and not full:
            value = value.replace("Загрузка JPEG — ВК ", "JPEG · ")
            value = re.sub(r"^ошибка \(фото (\d+) — (.*)\)$", r"фото \1 · \2", value)
        lines.append(f"{name} — {value}")
    report = "\n".join(lines)
    if full:
        return report[:2000]
    if units(report) <= 195:
        return report
    suffix = f"…\nПодробнее /status_{n}"
    return report.encode("utf-16-le")[:2*(195-units(suffix))].decode("utf-16-le","ignore")+suffix


def view(c):
    files = json.loads(c["photos"])
    i = c["pos"]
    n = c["post"]
    mode = c["mode"]

    def key(label, action):
        return {"text": label, "callback_data": f"p:{n}:{c['rev']}:{action}"}

    rows = []
    text = c["caption"]
    if mode in planner.MODES:
        title, rows = planner.panel(planner.get(db, n), mode, key)
        if title:
            shown = title + "\n\n" + text
            if units(shown) > 1024:
                shown = title + "\n\n" + text[:360] + "…"
            text = shown
        return text, files[i] if files else None, {"inline_keyboard": rows}
    if c["phase"] == "sent":
        rows = [[key("Проверить статус публикации", "status")]]
    elif mode == "confirm":
        rows = [[key("✅ Подтвердить публикацию", "yes")], [key("Назад", "back")]]
    elif mode == "discard":
        rows = [[key("Удалить черновик", "drop"), key("Назад", "back")]]
    elif mode in ("text", "add", "replace"):
        rows = [[key("Отмена", "back")]]
    else:
        if len(files) > 1:
            rows.append(
                [
                    key("‹", "prev"),
                    key(f"{i + 1} / {len(files)}", "info"),
                    key("›", "next"),
                ]
            )
        if text.strip() and units(text) <= 1024:
            rows.append(
                [key("Опубликовать сейчас", "publish"), key("🗓 Отложить", "schedule")]
            )
        rows.append([key("Изменить текст" if text else "Добавить текст", "text")])
        if len(files) < 10:
            rows[-1].append(key("Добавить фото", "add"))
        if files:
            rows.append([key("Заменить фото", "replace")])
            if len(files) > 1:
                rows[-1].append(key("Убрать фото", "remove"))
        rows.append([key("Отменить черновик", "discard")])
    hint = {
        "text": "Пришли новый текст одним сообщением.",
        "add": "Пришли фото или альбом для этого черновика.",
        "replace": f"Пришли одно фото взамен фото №{i + 1}.",
        "discard": "Удалить этот черновик?",
        "confirm": f"Опубликовать в {', '.join(TARGETS)}? Фото — {len(files)}.",
    }.get(mode, "")
    if mode == "edit" and not text.strip():
        hint = "Добавь текст перед публикацией."
    if c["note"]:
        hint = c["note"]
    if c["phase"] != "sent":
        head = f"Черновик №{n}" + (f" · фото {i + 1}/{len(files)}" if files else "")
        if units(text) > 1024:
            hint = "Сократи текст до 1024 символов."
        if hint:
            head += "\n" + hint
        shown = (head + "\n\n" + text).strip()
        if units(shown) <= 1024:
            text = shown
        elif not files:
            text = (
                shown
                if units(shown) <= 4096
                else head
                + "\nТекст длиннее 1024 символов. Сократи его.\n\n"
                + text[:350]
                + "…"
            )
        elif units(text) > 1024:
            text = (
                head
                + "\nТекст длиннее 1024 символов. Сократи его.\n\n"
                + text[:350]
                + "…"
            )
    return text, files[i] if files else None, {"inline_keyboard": rows}


def render(n):
    c = card(n)
    if not c or not c["dirty"] or c["album"] or c["due"] > time.time():
        return
    mid = c["mid"]
    last_file = db.execute("SELECT file FROM card_media WHERE post=?", (n,)).fetchone()
    file = None
    try:
        if c["phase"] == "cancelled":
            if mid:
                tg("deleteMessage", chat_id=EDITOR, message_id=mid)
        else:
            text, file, buttons = view(c)
            args = dict(chat_id=EDITOR, reply_markup=buttons)
            if not mid:
                if file:
                    sent = tg("sendPhoto", photo=file, caption=text, **args)
                else:
                    sent = tg(
                        "sendMessage",
                        text=text,
                        link_preview_options={"is_disabled": True},
                        **args,
                    )
                mid = sent["message_id"]
            elif file and last_file and last_file[0] == file:
                tg("editMessageCaption", message_id=mid, caption=text, **args)
            elif file:
                tg(
                    "editMessageMedia",
                    message_id=mid,
                    media=dict(type="photo", media=file, caption=text),
                    **args,
                )
            else:
                tg(
                    "editMessageText",
                    message_id=mid,
                    text=text,
                    link_preview_options={"is_disabled": True},
                    **args,
                )
    except Rejected as exc:
        if "message is not modified" not in str(exc).lower():
            print(f"Карточка {n}: {exc}", flush=True)
            if c["phase"] == "cancelled" and mid:
                tg(
                    "editMessageReplyMarkup",
                    chat_id=EDITOR,
                    message_id=mid,
                    reply_markup={"inline_keyboard": []},
                )
            elif "HTTP 429" in str(exc):
                db.execute("UPDATE cards SET due=? WHERE post=?", (time.time() + 15, n))
                db.commit()
                return
    db.execute("INSERT OR REPLACE INTO card_media VALUES(?,?)", (n, file))
    db.execute("UPDATE cards SET dirty=0,mid=?,due=0 WHERE post=?", (mid, n))
    db.commit()


def new_card():
    n = db.execute("INSERT INTO posts DEFAULT VALUES").lastrowid
    db.execute("INSERT INTO cards(post) VALUES(?)", (n,))
    return n


def accept(n, mode, caption, files):
    c = card(n)
    originals = json.loads(c["photos"])
    i = c["pos"]
    if mode == "text":
        if files or not caption.strip() or units(caption) > 1024:
            change(n, note="Нужен текст до 1024 символов без фото.")
            return
        files = originals
    elif mode in ("add", "replace"):
        if (
            not files
            or (mode == "replace" and len(files) != 1)
            or (mode == "add" and len(files) + len(originals) > 10)
        ):
            change(
                n,
                note="Нужно одно фото."
                if mode == "replace"
                else f"Можно добавить от 1 до {10 - len(originals)} фото.",
            )
            return
        caption = c["caption"] or caption
        if mode == "replace":
            originals[i] = files[0]
            files = originals
        else:
            i = len(originals)
            files = originals + files
    db.execute(
        "UPDATE posts SET caption=?,photos=? WHERE id=?",
        (caption, json.dumps(files), n),
    )
    change(n, pos=i, mode="edit", note="")


def receive(m):
    text = m.get("text", "")
    if re.fullmatch(
        r"/(?:start|id|new|preview|(?:status|retryvk|publish|draft)(?:_\d+)?)", text
    ):
        command(text)
        return
    file = m["photo"][-1]["file_id"] if m.get("photo") else None
    if not file and not text.strip() and not m.get("media_group_id"):
        tg(
            "sendMessage",
            chat_id=EDITOR,
            text="Пришли текст, фото или альбом фотографий.",
        )
        return
    group = m.get("media_group_id")
    if group:
        known = db.execute(
            "SELECT post FROM album_items WHERE album=? LIMIT 1", (group,)
        ).fetchone()
        if known:
            c = card(known[0])
            if c["album"] == group:
                add_part(c["post"], group, m, file)
            elif c["phase"] == "edit" and file and len(json.loads(c["photos"])) < 10:
                # A late part must invalidate the previous confirmation.
                accept(c["post"], "add", m.get("caption", ""), [file])
                change(c["post"], note="Получено ещё одно фото. Проверь порядок.")
            elif file:
                accept(new_card(), "edit", m.get("caption", ""), [file])
            return
    pending = db.execute(
        "SELECT post,mode FROM cards WHERE mode IN ('text','add','replace') AND album IS NULL"
    ).fetchone()
    n, mode = tuple(pending) if pending else (new_card(), "edit")
    if group:
        add_part(n, group, m, file)
    else:
        accept(n, mode, m.get("caption", text), [file] if file else [])


def add_part(n, group, m, file):
    db.execute(
        "INSERT OR IGNORE INTO album_items VALUES(?,?,?,?,?)",
        (group, m["message_id"], n, file, m.get("caption", "")),
    )
    change(n, album=group, due=time.time() + 1.6)


def finish_albums():
    for c in db.execute(
        "SELECT * FROM cards WHERE album IS NOT NULL AND due<=?", (time.time(),)
    ).fetchall():
        parts = db.execute(
            "SELECT file,caption FROM album_items WHERE album=? ORDER BY mid",
            (c["album"],),
        ).fetchall()
        n = c["post"]
        change(n, album=None, due=0)
        files = [x[0] for x in parts if x[0]]
        caption = "\n\n".join(x[1] for x in parts if x[1])
        if len(files) != len(parts) or len(files) > 10:
            if not c["mid"]:
                db.execute("UPDATE cards SET dirty=0 WHERE post=?", (n,))
                db.execute("UPDATE posts SET phase='cancelled' WHERE id=?", (n,))
                tg(
                    "sendMessage",
                    chat_id=EDITOR,
                    text="Пришли альбом только из фотографий, до 10 штук.",
                )
            else:
                change(n, note="Пришли только фотографии. Альбом не добавлен.")
        else:
            accept(n, c["mode"], caption, files)
    db.commit()


def click(q):
    m = q.get("message", {})
    match = re.fullmatch(
        r"p:(\d{1,18}):(\d{1,18}):([a-z]+[0-9]{0,2})", q.get("data", "")
    )
    if (
        not match
        or q["from"]["id"] != EDITOR
        or m.get("chat", {}).get("id") != EDITOR
        or m["chat"].get("type") != "private"
    ):
        return "Нет доступа", True
    n, rev, action = match.groups()
    n = int(n)
    c = card(n)
    if not c or m["message_id"] != c["mid"]:
        return "Карточка недоступна", False
    if c["phase"] == "sent":
        return status(n), True
    if (
        c["phase"] in ("edit", "planned")
        and c["rev"] == int(rev)
        and not c["album"]
        and (c["mode"] in planner.MODES or action == "schedule" and c["mode"] == "edit")
    ):
        return planner.choose(db, c, action, change, status)
    if c["phase"] != "edit" or c["rev"] != int(rev) or c["album"]:
        return "Карточка изменилась. Проверь её ещё раз.", False
    files = json.loads(c["photos"])
    i = c["pos"]
    mode = c["mode"]
    if action == "back":
        change(n, mode="edit", note="")
    elif mode == "confirm" and action == "yes":
        if not c["caption"].strip() or units(c["caption"]) > 1024:
            return "Проверь текст", True
        db.execute("UPDATE posts SET phase='sent' WHERE id=?", (n,))
        db.execute("INSERT INTO publish_jobs VALUES(?)", (n,))
        change(n, mode="sent", note="", pos=0)
        return "Публикация началась", False
    elif mode == "discard" and action == "drop":
        db.execute("UPDATE posts SET phase='cancelled' WHERE id=?", (n,))
        change(n, mode="cancelled")
        return "Черновик удалён", False
    elif mode != "edit":
        return "Заверши действие или нажми «Отмена»", False
    elif action in ("text", "add", "replace"):
        if db.execute(
            "SELECT 1 FROM cards WHERE mode IN ('text','add','replace') AND album IS NULL"
        ).fetchone():
            return "Сначала закончи правку другого черновика или нажми «Отмена».", True
        change(n, mode=action, note="")
        return {
            "text": "Пришли новый текст",
            "add": "Пришли фото или альбом",
            "replace": "Пришли одно новое фото",
        }[action], False
    elif action == "publish":
        change(n, mode="confirm", note="")
        return f"Фото — {len(files)}. Подтверди отправку.", False
    elif action == "discard":
        change(n, mode="discard", note="")
    elif action in ("prev", "next") and files:
        change(n, pos=(i + (1 if action == "next" else -1)) % len(files))
    elif action == "remove" and len(files) > 1:
        files.pop(i)
        db.execute("UPDATE posts SET photos=? WHERE id=?", (json.dumps(files), n))
        change(n, pos=min(i, len(files) - 1), note="")
    elif action == "info":
        return f"Фото {i + 1} из {len(files)}", False
    return "", False


def command(text):
    # Compatibility for older drafts and manual recovery of rejected deliveries.
    match = re.fullmatch(r"/(status|retryvk|publish|draft)(?:_([1-9]\d{0,17}))?", text)
    if match:
        action, raw = match.groups()
        p = (
            db.execute("SELECT * FROM posts WHERE id=?", (int(raw),)).fetchone()
            if raw
            else db.execute(
                "SELECT * FROM posts WHERE phase=? ORDER BY id DESC LIMIT 1",
                ("edit" if action == "draft" else "sent",),
            ).fetchone()
        )
        if p:
            n = p["id"]
            if p["phase"] == "sent":
                if action in ("retryvk", "publish") and raw:
                    # Only retry known failures. Do not start a missing delivery.
                    targets = ("VK",) if action == "retryvk" else TARGETS
                    for target in targets:
                        failed = db.execute(
                            "SELECT 1 FROM deliveries WHERE post=? AND target=? AND status LIKE 'ошибка%'",
                            (n, target),
                        ).fetchone()
                        if failed:
                            deliver(p, only=target)
                tg("sendMessage", chat_id=EDITOR, text=status(n, full=True))
                return
            if p["phase"] in ("ready", "edit"):
                db.execute("UPDATE posts SET phase='edit' WHERE id=?", (n,))
                db.execute("INSERT OR IGNORE INTO cards(post) VALUES(?)", (n,))
                change(n, note="")
                return
    if text == "/preview":
        old = db.execute(
            "SELECT id FROM posts WHERE phase IN ('edit','ready') ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if old:
            command(f"/draft_{old[0]}")
            return
    if text == "/new":
        new_card()
        return
    tg(
        "sendMessage",
        chat_id=EDITOR,
        text="Пришли текст, фото с подписью или альбом. Каждое сообщение создаёт отдельный черновик. Для правок используй кнопки под ним.",
    )


def dispatch(update):
    q = update.get("callback_query")
    if q:
        answer, alert = click(q)
    else:
        m = update.get("message", {})
        chat = m.get("chat", {})
        authorized = chat.get("id") == m.get("from", {}).get("id") == EDITOR
        if chat.get("type") != "private":
            print("Пропуск — нужен личный чат", flush=True)
        else:
            print("Получено личное сообщение.", "Редактор подтверждён" if authorized else "EDITOR_ID не совпадает. Отправь /id",flush=True)
            if m.get("text") == "/id":
                tg(
                    "sendMessage",
                    chat_id=chat["id"],
                    text=f"EDITOR_ID={m['from']['id']}" + (" — доступ есть" if authorized else " — нет доступа редактора"),
                )
            elif (
                m.get("text") == "/start"
                and chat.get("id") == ADMIN
                and ADMIN != EDITOR
            ):
                tg(
                    "sendMessage",
                    chat_id=ADMIN,
                    text="Уведомления о связи с ВК включены.",
                )
            elif chat.get("id") == m.get("from", {}).get("id") == EDITOR:
                receive(m)
    db.execute("UPDATE cursor_state SET offset=?", (update["update_id"] + 1,))
    db.commit()
    if q:
        try:
            tg(
                "answerCallbackQuery",
                callback_query_id=q["id"],
                text=answer,
                show_alert=alert,
            )
        except (requests.RequestException, Rejected):
            pass


def service():
    finish_albums()
    planner.tick(db, change)
    for row in db.execute(
        "SELECT post FROM cards WHERE dirty=1 AND due<=?", (time.time(),)
    ).fetchall():
        try:
            render(row[0])
        except (requests.RequestException, Rejected) as exc:
            print("Ошибка обновления карточки", row[0], type(exc).__name__, flush=True)
            db.execute(
                "UPDATE cards SET due=? WHERE post=?", (time.time() + 10, row[0])
            )
            db.commit()
    for p in db.execute(
        "SELECT posts.* FROM posts JOIN publish_jobs ON post=id"
    ).fetchall():
        for target in TARGETS:
            if not db.execute(
                "SELECT 1 FROM deliveries WHERE post=? AND target=?", (p["id"], target)
            ).fetchone():
                deliver(p, only=target)
        db.execute("DELETE FROM publish_jobs WHERE post=?", (p["id"],))
        db.commit()
    for p in db.execute(
        """SELECT posts.* FROM posts JOIN deliveries ON post=id
            WHERE target='VK' AND status=? AND phase='sent'""",
        (PENDING,),
    ).fetchall():
        deliver(p, resume=True)
    return bool(
        db.execute("SELECT 1 FROM cards WHERE dirty=1 LIMIT 1").fetchone()
        or db.execute(
            "SELECT 1 FROM deliveries WHERE status=? LIMIT 1", (PENDING,)
        ).fetchone()
    )


ADMIN = int(os.getenv("ADMIN_ID") or 0)
boot = time.time()
next_check = 0


def watch():
    global next_check
    now = time.time()
    if not ADMIN or now < next_check:
        return
    next_check = now + 30
    state = queue.bridge_state()
    reason = ""
    if state and state[1]:
        reason = (
            "ВК прервал обработку. Проверь доступ к фото и подключи воркер заново. "
            + state[1][:100]
        )
    elif now - boot > 180 and (not state or now - state[0] > 180):
        reason = "Нет запросов от вкладки ВК более 3 минут. Проверь браузер, авторизацию и воркер."
    elif not state or now - state[0] > 180:
        return
    old = db.execute("SELECT value FROM alarms WHERE name='bridge'").fetchone()
    if reason != (old[0] if old else ""):
        tg(
            "sendMessage",
            chat_id=ADMIN,
            text=reason or "Вкладка ВК снова запрашивает задания.",
        )
        db.execute("INSERT OR REPLACE INTO alarms VALUES('bridge',?)", (reason,))
        db.commit()


def main():
    print("Редактор запущен", flush=True)
    pause = 2
    checked=False
    last_report=0
    while True:
        try:
            if not checked:
                identity=tg("getMe")
                print("Подключён @"+identity["username"], "EDITOR_ID задан" if EDITOR else "EDITOR_ID отсутствует", flush=True)
                if tg("getWebhookInfo").get("url"):
                    print("Включён webhook. Одновременно использовать getUpdates нельзя. Настройки не изменены.",flush=True)
                    return
                print("Ожидаю личное сообщение /id",flush=True)
                checked=True
            busy = service()
            watch()
            offset = db.execute("SELECT offset FROM cursor_state").fetchone()[0]
            updates = tg(
                "getUpdates",
                offset=offset,
                timeout=1 if busy else planner.wait(db),
                allowed_updates=["message", "callback_query"],
            )
            if updates or time.monotonic()-last_report>=25 or not last_report:
                print("getUpdates OK, получено",len(updates),flush=True)
                last_report=time.monotonic()
            if pause > 2:
                print("Соединение с Telegram восстановлено", flush=True)
            pause = 2
            for update in updates:
                dispatch(update)
        except requests.exceptions.ProxyError:
            db.rollback()
            print(f"Прокси недоступен. Следующая проверка через {pause} с.", flush=True)
            time.sleep(pause)
            pause = min(pause * 2, 30)
        except (
            requests.RequestException,
            Rejected,
            ValueError,
            sqlite3.OperationalError,
        ) as exc:
            db.rollback()
            print("Ошибка связи или базы", type(exc).__name__, flush=True)
            time.sleep(3)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Бот остановлен")
