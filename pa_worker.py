"""Authenticated VK photo queue for PythonAnywhere WSGI. No Telegram polling here."""
import os
import secrets
import time
from flask import Flask, request, abort
from photos import bridge_state, GROUP, connect, upload, attachment

app = Flask(__name__, static_folder=None)
app.config['MAX_CONTENT_LENGTH'] = 16384
origin = 'https://destinykeyy1.github.io'
secret = os.environ['VK_WORKER_SECRET']
appid = int(os.environ['VK_APP_ID'])
if len(secret)<32 or not secret.isascii() or any(ch.isspace() for ch in secret):
    raise ValueError('Проверь VK_WORKER_SECRET. Нужен случайный ASCII секрет от 32 символов без пробелов.')

@app.after_request
def headers(response):
    response.headers['Cache-Control']='no-store'
    response.headers['X-Frame-Options']='DENY'
    if request.headers.get('Origin')==origin:
        response.headers['Access-Control-Allow-Origin']=origin
        response.headers['Access-Control-Allow-Headers']='Authorization, Content-Type'
        response.headers['Access-Control-Allow-Methods']='POST, OPTIONS'
        response.headers['Access-Control-Max-Age']='600'
        response.vary.add('Origin')
    return response

@app.get('/')
@app.get('/health')
def health():
    return 'Воркер ВК работает. Подключись через мини-приложение ВК.',200,{'Content-Type':'text/plain; charset=utf-8'}

@app.post('/job')
def job():
    if request.headers.get('Origin')!=origin or not secrets.compare_digest(
        request.headers.get('Authorization','').encode(),('Bearer '+secret).encode()):
        abort(403)
    d=request.get_json()
    if not isinstance(d,dict) or d.get('op') not in ('ping','next','upload','done','fail'):
        abort(400)
    if d.get('appId')!=appid or d.get('group')!=GROUP:
        return {'error':f'Проверьте ID. Воркер ожидает приложение {appid} и группу {GROUP}.'},409
    if d['op']=='ping':
        return {'ok':True}
    if d['op'] in ('next','done'):
        bridge_state('')
    elif d['op']=='fail':
        bridge_state(str(d.get('error',''))[:100])
    if d['op']!='next' and not isinstance(d.get('lease'),str):
        abort(400)
    with connect() as db:
        if d["op"] == "next":
            lease = secrets.token_hex(16)
            row = db.execute(
                """UPDATE jobs SET lease=?, until_ts=? WHERE rowid=(
              SELECT rowid FROM jobs WHERE gid=? AND until_ts<? AND result IS NULL
              AND error IS NULL ORDER BY rowid LIMIT 1)""",
                (lease, int(time.time()) + 180, GROUP, time.time()),
            ).rowcount
            if row:
                print("Фото взято из очереди", flush=True)
                return {"lease": lease}
            active, failed, other = db.execute(
                """SELECT count(CASE WHEN gid=? AND error IS NULL THEN 1 END),
                count(CASE WHEN gid=? AND error IS NOT NULL THEN 1 END),
                count(CASE WHEN gid<>? AND error IS NULL THEN 1 END)
                FROM jobs WHERE result IS NULL""",
                (GROUP, GROUP, GROUP),
            ).fetchone()
            return dict(lease=None, active=active, failed=failed, other=other)
        args = (d["lease"], GROUP)
        row = db.execute(
            "SELECT jpg FROM jobs WHERE lease=? AND gid=?", args
        ).fetchone()
        if not row:
            abort(409)
        if d["op"] == "upload":
            try:
                return upload(d["url"], row[0])
            except (ValueError, RuntimeError) as exc:
                return {"error": str(exc)}, 400
        if d["op"] == "done":
            db.execute(
                "UPDATE jobs SET result=?, jpg=NULL, lease=NULL WHERE lease=? AND gid=?",
                (attachment(d["photo"]), *args),
            )
        elif d["op"] == "fail":
            db.execute(
                "UPDATE jobs SET error=?,lease=NULL WHERE lease=? AND gid=?",
                (str(d["error"])[:150], *args),
            )
        else:
            abort(400)
        return {"ok": True}


