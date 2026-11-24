import unittest
from unittest.mock import patch
from fastapi.testclient import TestClient
import main

class ApiTests(unittest.TestCase):
    def setUp(self): self.client=TestClient(main.app)
    def test_invalid_slot(self): self.assertEqual(self.client.post('/deploy',json={'slot':'root'}).status_code,422)
    def test_no_shell_endpoint(self): self.assertEqual(self.client.post('/execute',json={'command':'id'}).status_code,404)
    def test_disallow_action(self): self.assertEqual(self.client.post('/services/telegram/enable').status_code,404)
    def test_unknown_slot(self): self.assertEqual(self.client.post('/services/root/start').status_code,404)
    def test_approved_submission(self):
        payload={'slot':'telegram','repo':'https://github.com/example/bot.git'}
        cfg={'telegram':{'enabled':True,'repos':[payload['repo']],'env_keys':[]}}
        with patch.object(main,'config',return_value=cfg),patch.object(main,'enqueue',return_value={'id':'test'}) as submit:
            r=self.client.post('/deploy',json=payload);self.assertEqual(r.status_code,202);submit.assert_called_once()
    def test_denied_submission(self):
        with patch.object(main,'config',return_value={'telegram':{'enabled':False}}):
            self.assertEqual(self.client.post('/deploy',json={'slot':'telegram'}).status_code,400)
if __name__=='__main__': unittest.main()
