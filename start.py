"""Start the existing local VK worker and Telegram polling loop together."""
import os
from pathlib import Path
import sqlite3
import sys
import threading
import urllib.request

ROOT = Path(__file__).resolve().parent


def start():
    if sqlite3.sqlite_version_info < (3, 35):
        raise SystemExit("Нужен SQLite 3.35 или новее. Обнови Python до 3.12.")
    from dotenv import load_dotenv
    from waitress import create_server
    if not (ROOT / ".env").is_file():
        raise SystemExit("Нет .env рядом со start.py. Скопируй свой рабочий .env в эту папку.")
    load_dotenv(ROOT / ".env", override=True, encoding="utf-8-sig")
    missing = [k for k in ("TG_TOKEN","TG_CHANNEL","VK_GROUP","VK_TOKEN","VK_APP_ID","VK_WORKER_SECRET") if not os.getenv(k,"").strip()]
    if missing:
        raise SystemExit("Заполни в .env — "+", ".join(missing))
    for k in ("VK_APP_ID","ADMIN_ID","EDITOR_ID"):
        value=os.getenv(k,"").strip()
        if (k=="VK_APP_ID" or value) and not value.isdecimal():
            raise SystemExit(f"Проверь {k} в .env. Нужен числовой ID.")
    os.environ["BOT_DATA"]=str(ROOT)
    import worker
    if "--check" in sys.argv:
        with worker.app.test_client() as client:
            assert client.get('/health').status_code==200
            assert client.get('/').status_code==200
        print("Настройки и локальная страница проверены. Отправки не было.")
        return
    try:
        server=create_server(worker.app,host="127.0.0.1",port=8090)
    except OSError:
        raise SystemExit("Не удалось открыть 127.0.0.1:8090. Закрой предыдущий worker.py или start.py.")
    thread=threading.Thread(target=server.run,daemon=True)
    thread.start()
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open("http://127.0.0.1:8090/health",timeout=5) as r:
            if r.status!=200:raise SystemExit("Воркер не отвечает.")
        print("Воркер запущен. Для фото открой своё мини-приложение ВК и подключи воркер.",flush=True)
        import bot
        if not bot.EDITOR:
            print("Отправь /id боту, укажи EDITOR_ID в .env и перезапусти.")
        bot.main()
    finally:
        server.close()


if __name__=="__main__":
    try:
        start()
    except KeyboardInterrupt:
        print("Остановлено.")
    except ModuleNotFoundError as e:
        raise SystemExit(f"Нет модуля {e.name}. Проверь файлы комплекта и выполни python -m pip install -r requirements.txt")
    except (ValueError,sqlite3.Error,OSError) as exc:
        raise SystemExit(f"Ошибка запуска — {exc}") from None
