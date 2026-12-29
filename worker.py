import os, secrets, time
from flask import Flask, request, abort, render_template_string
from photos import bridge_state, GROUP, connect, upload, attachment

app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = 16384
secret = os.environ["VK_WORKER_SECRET"]
if len(secret) < 32 or not secret.isascii():
    raise ValueError("Нужен случайный ASCII секрет от 32 символов")


@app.after_request
def protect(response):
    response.headers["Content-Security-Policy"] = (
        "frame-ancestors 'none'; connect-src 'self'"
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/health")
def health():
    return (
        "Воркер отвечает. Проверка не меняет очередь.",
        200,
        {"Content-Type": "text/plain; charset=utf-8"},
    )


@app.get("/")
def home():
    return render_template_string(
        r"""
<!doctype html><html lang="ru"><meta charset="utf-8"><title>Воркер ВК</title>
<style>body{font:17px/1.5 system-ui;margin:32px}button,input{padding:10px;font:inherit;width:100%;box-sizing:border-box;margin-bottom:12px}</style>
<h2>Воркер запущен</h2>
<p id="status">Нажми «Подключить воркер» в приложении ВК на этом компьютере. Если окно уже открыто оттуда, но ничего не меняется, браузер мог разорвать связь между окнами.</p>
<p id="health">Проверяю Python…</p><p id="requests"></p><form hidden><input type="password" placeholder="VK_WORKER_SECRET" autocomplete="off"><button>Разрешить подключение</button></form>
<output></output>
<script>
const form=document.querySelector('form'), field=document.querySelector('input'),
 statusLine=document.querySelector('#status'), out=document.querySelector('output');
let linked=false, last=0;
const health=document.querySelector('#health'), activity=document.querySelector('#requests');
async function heartbeat(){
 try{
   const r=await fetch('/health',{cache:'no-store',signal:AbortSignal.timeout(4500)});
   health.textContent=r.ok?'Python отвечает · '+new Date().toLocaleTimeString():'Проверка Python — HTTP '+r.status;
 }catch{
   health.textContent='Python не отвечает на 127.0.0.1:8090. Проверь терминал worker.py.';
 }
 if(last && Date.now()-last>90000) activity.textContent='Более 90 с без запросов из ВК. Вернись на вкладку ВК и проверь сообщение под кнопками.';
}
heartbeat();setInterval(heartbeat,7000);
window.addEventListener('message',e=>{
 if(linked||!opener||e.source!==opener||e.origin!=='https://destinykeyy1.github.io'
    ||e.data?.type!=='connect'||!e.ports[0])return;
 linked=true;
 const port=e.ports[0];
 if(e.data.appId!=={{appid}}||e.data.group!=={{group}}){
   const differences=[];
   if(e.data.appId!=={{appid}})differences.push('VK_APP_ID — ВК передал '+e.data.appId+', воркер ожидает {{appid}}.');
   if(e.data.group!=={{group}})differences.push('VK_GROUP — введено '+e.data.group+', воркер ожидает {{group}}.');
   statusLine.textContent=differences.join(' ');port.postMessage('mismatch');return;
 }
 statusLine.textContent='Запрос от '+e.origin+' для группы {{group}}. Введи секрет воркера только если это твой адрес GitHub Pages.';
 form.hidden=false;
 form.onsubmit=async ev=>{
   ev.preventDefault();
   const secret=field.value.trim();
   if(!/^[!-~]{32,}$/.test(secret)){out.textContent='Вставь только значение VK_WORKER_SECRET из .env без кавычек, пробелов и названия переменной.';return}
   async function send(data){
     const budget=data.op==='upload'?73000:15000;
     const r=await fetch('/job',{signal:AbortSignal.timeout(budget),method:'POST',headers:{Authorization:'Bearer '+secret,'Content-Type':'application/json'},body:JSON.stringify(data)});
     if(r.status===403)return {error:'Проверьте VK_WORKER_SECRET'};
     return r.json().catch(()=>({error:'HTTP '+r.status}));
   }
   out.textContent='Проверяю подключение…';
   const check=await send({op:'ping'}).catch(()=>({error:'Нет ответа на POST /job. Проверь строку «Python» выше и терминал worker.py.'}));
   if(!check.ok){out.textContent=check.error;return}
   field.value='';form.hidden=true;out.textContent='';
   statusLine.textContent='Подключено. Вернись в приложение ВК и оставь оба окна открытыми.';
   last=Date.now();
   port.onmessage=async msg=>{
     last=Date.now();
     const op=msg.data.op;
     activity.textContent='Запрос из ВК · '+new Date().toLocaleTimeString()+' · '+op;
     const result=await send(msg.data).catch(()=>({error:'Нет связи с воркером'}));
     if(result.error)out.textContent=result.error;
     else if(op==='next')out.textContent=result.lease?'Воркер взял фото для загрузки.':'Нет свободных заданий. В работе — '+result.active+', с ошибкой — '+result.failed+', в других группах ожидают — '+result.other;
     else if(op==='done')out.textContent='ID фото записан в очередь.';
     msg.ports[0].postMessage(result);
   };
   port.postMessage('connected');
 };
});
if(opener)opener.postMessage('worker-ready','*');
</script></html>
""",
        appid=int(os.environ["VK_APP_ID"]),
        group=GROUP,
    )


@app.post("/job")
def job():
    if not secrets.compare_digest(
        request.headers.get("Authorization", "").encode(), ("Bearer " + secret).encode()
    ):
        abort(403)
    d = request.get_json()
    if d["op"] in ("next", "done"):
        bridge_state("")
    elif d["op"] == "fail":
        bridge_state(str(d.get("error", ""))[:100])
    if d["op"] == "ping":
        print("Подключение подтверждено", flush=True)
        return {"ok": True}
    with connect() as db:
        if d["op"] == "next":
            lease = secrets.token_hex(16)
            row = db.execute(
                """UPDATE jobs SET lease=?, until_ts=? WHERE rowid=(
              SELECT rowid FROM jobs WHERE gid=? AND until_ts<? AND result IS NULL
              AND error IS NULL ORDER BY rowid LIMIT 1) RETURNING id""",
                (lease, int(time.time()) + 180, GROUP, time.time()),
            ).fetchone()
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


if __name__ == "__main__":
    from waitress import serve
    from dotenv import dotenv_values
    from photos import ROOT, DB

    print(f"Очередь — {DB}", flush=True)
    settings = dotenv_values(ROOT / ".env")
    print(f"VK_APP_ID={int(os.environ['VK_APP_ID'])}, VK_GROUP={GROUP}", flush=True)
    for name in ("VK_APP_ID", "VK_GROUP"):
        if settings.get(name) and settings[name] != os.getenv(name):
            print(f"{name} задан в окружении и перекрывает .env", flush=True)
    serve(app, host="127.0.0.1", port=8090)
