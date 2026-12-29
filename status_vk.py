"""Read-only delivery diagnostics. No network or bot imports."""
import hashlib
import json
import sqlite3
import time
from pathlib import Path
from contextlib import closing

root = Path(__file__).resolve().parent

def read(name):
    return sqlite3.connect((root / name).as_uri() + '?mode=ro', uri=True, timeout=5)

def report(number=None):
    with closing(read('drafts.sqlite')) as drafts:
        row = drafts.execute("""SELECT id,photos FROM posts WHERE phase='sent'
            AND (? IS NULL OR id=?) ORDER BY id DESC LIMIT 1""",(number,number)).fetchone()
        if not row:
            return ['Нет утверждённых постов.']
        n, files = row[0], json.loads(row[1])
        states = dict(drafts.execute('SELECT target,status FROM deliveries WHERE post=?',(n,)))
    lines = [f'Пост {n}. Фото в черновике — {len(files)}']
    for name in ('Telegram','VK'):
        state=states.get(name,'нет записи о начале отправки')
        if name=='Telegram' and state.startswith('ошибка'):
            state='ошибка'
        lines.append(f'{name} — {state}')
    if not files or not (root/'queue.sqlite').exists():
        return lines + ([] if not files else ['Нет файла очереди.'])
    saved=0
    with closing(read('queue.sqlite')) as q:
        for i, file_id in enumerate(files):
            suffix=f":{n}:{i}:"+hashlib.sha256(file_id.encode()).hexdigest()
            rows=q.execute("""SELECT result IS NOT NULL, error IS NOT NULL,
                lease IS NOT NULL, until_ts FROM jobs WHERE id LIKE ?""",('%'+suffix,)).fetchall()
            if not rows:
                state='бот ещё не добавил в очередь'
            elif len(rows)>1:
                state='есть записи для разных групп'
            else:
                done, error, active, until=rows[0]
                if done:
                    state='ID получен'
                    saved+=1
                elif error:
                    state='ошибка обработки'
                elif active:
                    left=max(0,int(until-time.time()))
                    state=f'в обработке, до разрешения повтора {left} с' if left else 'срок обработки истёк, доступно воркеру'
                else:
                    state='ждёт воркер'
            lines.append(f'Фото {i+1} — {state}')
    return lines+[f'Получено ID — {saved} из {len(files)}']

if __name__=='__main__':
    import sys
    try:
        print(*report(int(sys.argv[1]) if len(sys.argv)>1 else None),sep='\n')
    except sqlite3.Error:
        print('Не удалось прочитать базы. Положи status_vk.py рядом с bot.py и drafts.sqlite.')
