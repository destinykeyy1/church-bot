import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

# Import only an isolated copy, never the live databases or .env.
sandbox = tempfile.TemporaryDirectory()
for name in ('bot.py','worker.py','photos.py','index.html','browser.min.js'):
    shutil.copy(Path(__file__).with_name(name), sandbox.name)
sys.path.insert(0,sandbox.name)
os.environ.update(TG_TOKEN='test',TG_CHANNEL='test',EDITOR_ID='33',MAX_TOKEN='',
                  VK_GROUP='https://vk.com/club123',VK_APP_ID='45',VK_TOKEN='community',
                  VK_WORKER_SECRET='a'*40)
import bot, worker
client=worker.app.test_client()

def job(op,**params):
    return client.post('/job',json=dict(op=op,**params),headers={'Authorization':'Bearer '+'a'*40})

class Integration(unittest.TestCase):
    def setUp(self):
        for name in ('tg','vk','picture'):
            m=patch.object(bot,name)
            setattr(self,name,m.start())
            self.addCleanup(m.stop)
        self.picture.side_effect=lambda fid: ('image.jpg',b'\xff\xd8\xff'+fid.encode(),'image/jpeg')
        bot.handle({'text':'/new'})
        self.n=bot.db.execute('SELECT max(id) FROM posts').fetchone()[0]
        self.cmd={'text':f'/publish_{self.n}'}
        bot.handle({'text':'Текст'})

    def publish(self, ids):
        for fid in ids:
            bot.handle({'photo':[{'file_id':fid}]})
        bot.handle({'text':'/preview'})
        self.tg.reset_mock()
        return bot.handle(self.cmd)

    def test_album(self):
        self.assertIn(bot.PENDING,self.publish(['X','Y']))
        self.vk.assert_not_called()
        for i in [1,2]:
            lease=job('next').json['lease']
            with patch('requests.post') as send:
                send.return_value.json.return_value=dict(photo='[1]',server=9,hash='h')
                response=job('upload',lease=lease,url='https://pu.vk.com/c123/upload.php?act=wall')
                self.assertEqual(response.json['hash'],'h')
                self.assertEqual(send.call_args.kwargs['files']['photo'][1][-1:],b'XY'[i-1:i])
            job('done',lease=lease,photo=dict(id=i,owner_id=-123))
            bot.resume_vk()
        bot.handle(self.cmd)
        self.vk.assert_called_once_with('wall.post',owner_id=-123,from_group=1,message='Текст',
                                      attachments='photo-123_1,photo-123_2')
        self.assertEqual(sum(call.args[0]=='sendMediaGroup' for call in self.tg.call_args_list),1)

    def test_retry(self):
        self.publish(['A'])
        lease=job('next').json['lease']
        job('fail',lease=lease,error='photos.saveWallPhoto VK 15')
        bot.resume_vk()
        self.vk.assert_not_called()
        bot.handle({'text':'/new'})
        bot.handle(self.cmd)
        job('done',lease=job('next').json['lease'],photo=dict(id=7,owner_id=55))
        bot.resume_vk()
        self.assertEqual(self.vk.call_args.kwargs['attachments'],'photo55_7')
        self.assertEqual(sum(c.args[0]=='sendPhoto' for c in self.tg.call_args_list),1)

    def test_text(self):
        self.publish([])
        self.assertEqual(self.vk.call_args.kwargs['attachments'],'')

    def test_unknown(self):
        self.vk.side_effect=TimeoutError()
        self.assertIn('проверить вручную',self.publish([]))
        bot.handle(self.cmd)
        self.vk.assert_called_once()

    def test_web(self):
        self.assertEqual(client.post('/job').status_code,403)
        html=client.get('/').text
        self.assertIn('appId!==45',html)
        self.assertNotIn('a'*40,html)
        with self.assertRaises(ValueError):
            bot.queue.upload('https://vk.com.example.org/upload', b'\xff\xd8\xff')
