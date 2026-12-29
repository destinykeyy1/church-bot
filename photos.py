import json
import time
import os, re, sqlite3
from pathlib import Path
from urllib.parse import urlsplit
import requests

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
raw_group = os.getenv("VK_GROUP", "").strip()
match = re.fullmatch(
    r"(?:(?:https?://)?(?:www\.)?vk\.(?:com|ru)/)?(?:club|public|-)?([1-9][0-9]*)/?",
    raw_group,
)
if not match:
    raise ValueError("VK_GROUP — укажите числовой ID сообщества")
GROUP = int(match[1])
VERSION = "5.199"
DB = Path(os.environ.get("BOT_DATA") or ROOT) / "queue.sqlite"


def bridge_state(update=None):
    with connect() as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS bridge(gid INTEGER PRIMARY KEY, seen INTEGER, problem TEXT)"
        )
        if update is not None:
            import time

            db.execute(
                "INSERT OR REPLACE INTO bridge VALUES(?,?,?)",
                (GROUP, int(time.time()), update),
            )
        return db.execute(
            "SELECT seen,problem FROM bridge WHERE gid=?", (GROUP,)
        ).fetchone()


def check(blob):
    if not blob.startswith(b"\xff\xd8\xff") or len(blob) > 10_000_000:
        raise ValueError("Ожидается JPEG из Telegram до 10 МБ")


def upload(url, blob):
    check(blob)
    u = urlsplit(url)
    if (
        u.scheme != "https"
        or u.port not in (443, None)
        or u.username is not None
        or not re.fullmatch(
            r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:vk\.com|vk\.ru|userapi\.com|vkuserphoto\.ru)",
            u.hostname or "",
        )
        or not re.fullmatch(r"/(?:[a-zA-Z0-9_-]+/)*upload[a-zA-Z0-9_.-]*", u.path)
        or "\\" in url
    ):
        raise ValueError("Проверьте домен и путь upload_url")

    def fail(reason):
        message = f"ВК {reason} ({len(blob)} байт)"
        print(message, flush=True)
        raise RuntimeError(message) from None

    try:
        for attempt in range(2):
            try:
                r = requests.post(
                    url,files={"photo":("photo.jpg",blob,"image/jpeg")},
                    timeout=(6, 50),allow_redirects=False)
                break
            except requests.exceptions.ProxyError as exc:
                code = re.search(r"Tunnel connection failed: (\d{3})", str(exc))
                if attempt==0 and code and code[1] in ("502","503","504"):
                    time.sleep(2)
                    continue
                label = " CONNECT="+code[1] if code else ""
                fail(f"ProxyError{label} {u.hostname}")
    except requests.exceptions.SSLError:
        fail("ошибка TLS при проверке сертификата или соединении")
    except requests.Timeout:
        fail("сервер загрузки не ответил вовремя")
    except requests.ConnectionError:
        fail("нет соединения с сервером загрузки")
    except requests.RequestException as exc:
        fail("сетевая ошибка " + type(exc).__name__)

    http = f"HTTP {r.status_code}"
    if r.status_code == 405:
        allowed = ",".join(
            m
            for m in ("GET", "HEAD", "POST", "OPTIONS", "PUT")
            if m in r.headers.get("Allow", "").upper()
        )
        endpoint = u.path.rsplit("/", 1)[-1]
        if endpoint not in ("upload", "upload.php", "upload_photo.php"):
            endpoint = "upload…"
        fail(f"{http} POST {u.hostname}/{endpoint} Allow={allowed or '—'}")
    if 300 <= r.status_code < 400:
        fail(http + ", сервер перенаправил загрузку")
    try:
        d = r.json()
    except ValueError:
        body = r.content.lstrip()
        kind = (
            "пустой ответ"
            if not body
            else (
                "HTML или XML" if body.startswith(b"<") else "ответ не в формате JSON"
            )
        )
        fail(f"{http}, {kind}")
    if not isinstance(d, dict):
        fail(http + ", неожиданный тип JSON " + type(d).__name__)
    if isinstance(d.get("response"), dict) and "photo" not in d:
        d = d["response"]
    # Do not expose URLs, request parameters, signed fields or raw responses.
    if d.get("error") or d.get("error_code") or r.status_code >= 400:
        err = d.get("error")
        details = err if isinstance(err, dict) else d
        code = details.get("error_code", details.get("code", err))
        label = f", код {code}" if re.fullmatch(r"-?[0-9]{1,8}", str(code)) else ""
        msg = str(details.get("error_msg") or details.get("message") or err).lower()
        for word, hint in [
            ("ip address", "IP-адрес"),
            ("invalid ip", "IP-адрес"),
            ("signature", "подпись"),
            ("hash", "hash"),
            ("expired", "срок действия"),
            ("access", "доступ"),
            ("size", "размер файла"),
            ("format", "формат"),
            ("photo", "фото"),
            ("file", "файл"),
        ]:
            if word in msg:
                label += ", упоминается " + hint
                break
        fail(http + ", ошибка сервера загрузки" + label)
    missing = [k for k in ("server", "photo", "hash") if k not in d]
    if missing:
        fail(http + ", нет полей " + ", ".join(missing))
    photo = d["photo"]
    if isinstance(photo, (list, dict)):
        photo = json.dumps(photo, ensure_ascii=False, separators=(",", ":"))
    if not isinstance(photo, str) or re.sub(r"\s+", "", photo) in (
        "",
        "[]",
        "{}",
        "null",
    ):
        fail(http + ", пустое поле photo. Попробуйте другой JPEG")
    if not isinstance(d["hash"], str) or not d["hash"].strip():
        fail(http + ", пустой или неверный hash")
    if not re.fullmatch(r"-?[0-9]{1,20}", str(d["server"])):
        fail(http + ", неверное поле server")
    return dict(server=int(d["server"]), hash=d["hash"], photo=photo)


def attachment(p):
    owner, pid = int(p["owner_id"]), int(p["id"])
    key = p.get("access_key")
    if not owner or pid <= 0 or (key and not re.fullmatch("[a-zA-Z0-9_-]+", key)):
        raise ValueError("Некорректный ID фото")
    return f"photo{owner}_{pid}" + ("_" + key if key else "")


def connect():
    db = sqlite3.connect(DB, timeout=10)
    db.execute("""CREATE TABLE IF NOT EXISTS jobs(
        id TEXT PRIMARY KEY, gid INTEGER, jpg BLOB, lease TEXT,
        until_ts INTEGER DEFAULT 0, result TEXT, error TEXT)""")
    return db


def enqueue(job, blob):
    check(blob)
    with connect() as db:
        db.execute(
            "INSERT OR IGNORE INTO jobs(id,gid,jpg) VALUES(?,?,?)", (job, GROUP, blob)
        )


def result(job):
    with connect() as db:
        row = db.execute(
            "SELECT result,error FROM jobs WHERE id=? AND gid=?", (job, GROUP)
        ).fetchone()
        if not row:
            raise KeyError(job)
        if row[1]:
            raise RuntimeError(row[1])
        return row[0]


def retry(job):
    with connect() as db:
        db.execute(
            "UPDATE jobs SET error=NULL, until_ts=0 WHERE id=? AND gid=? AND error IS NOT NULL",
            (job, GROUP),
        )


def exists(job):
    with connect() as db:
        return bool(
            db.execute(
                "SELECT 1 FROM jobs WHERE id=? AND gid=?", (job, GROUP)
            ).fetchone()
        )
