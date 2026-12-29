"""Upload one local JPEG through the queue without publishing anything."""
from pathlib import Path
import sys
import time
import uuid
import photos

if __name__ == '__main__':
    key = 'check:' + uuid.uuid4().hex
    photos.enqueue(key, Path(sys.argv[1]).read_bytes())
    print('Жду обработчик ВК. Для отмены нажмите Ctrl+C.', flush=True)
    try:
        for _ in range(120):
            ref = photos.result(key)
            if ref:
                print(ref)
                break
            time.sleep(2)
        else:
            raise SystemExit('Нет ответа за 4 минуты. Проверьте вкладку ВК.')
    except RuntimeError as exc:
        raise SystemExit(str(exc))
    finally:
        with photos.connect() as db:
            db.execute('DELETE FROM jobs WHERE id=?',(key,))
