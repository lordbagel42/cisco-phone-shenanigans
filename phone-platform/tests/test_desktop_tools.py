import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from phone_platform.notifier import poll
from phone_platform import task_agi


class DesktopToolsTests(unittest.TestCase):
    def test_notifier_deduplicates_without_disclosing_task_contents(self):
        with tempfile.TemporaryDirectory() as tmp:
            client=Mock(base_url='http://localhost:8088')
            client.request.return_value={'items':[{'id':'codex:1','state':'waiting','title':'Private title','questions':[{'id':'q1'}]}]}
            seen=[]
            path=Path(tmp)/'seen.json'
            with patch('phone_platform.notifier.subprocess.Popen') as popen, patch('phone_platform.notifier.threading.Thread'):
                poll(client,path,seen)
                poll(client,path,json.loads(path.read_text()))
                self.assertEqual(1,popen.call_count)
                self.assertNotIn('Private title',str(popen.call_args))
                self.assertIn('--action=default=Open question',popen.call_args.args[0])
                client.request.return_value['items'][0]['questions']=[{'id':'q2'}]
                poll(client,path,seen)
                self.assertEqual(2,popen.call_count)

    def test_agi_uses_channel_id_for_one_launch_and_validates_destination(self):
        client=Mock(base_url='http://localhost:8088')
        client.token_file.read_text.return_value='private-token'
        response=Mock()
        response.read.return_value=b'{"extension":"611123"}'
        opener=Mock()
        opener.open.return_value.__enter__=Mock(return_value=response)
        opener.open.return_value.__exit__=Mock(return_value=False)
        with patch.object(task_agi,'Client',return_value=client), patch.object(task_agi.urllib.request,'build_opener',return_value=opener), patch.object(task_agi.sys,'argv',['task','890001']), patch.object(task_agi.sys,'stdin',io.StringIO('agi_uniqueid: channel-42\n\n200 result=1\n')), patch.object(task_agi.sys,'stdout',io.StringIO()) as output:
            task_agi.main()
            self.assertIn('611123',output.getvalue())
            request=opener.open.call_args.args[0]
            self.assertEqual('agi:channel-42',request.get_header('Idempotency-key'))
            self.assertEqual('http://localhost:8088/api/v1/task-templates/890001/run',request.full_url)
