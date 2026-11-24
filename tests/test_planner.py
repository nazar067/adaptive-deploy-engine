import unittest
from planner import release_plan, activation_plan
from model import Deploy, authorize

class PlannerTests(unittest.TestCase):
    def test_first_python(self): self.assertEqual(dict(release_plan(ready=False,dependency_ready=False,python=True)),{'checkout':True,'dependencies':True,'build':False})
    def test_same_release(self): self.assertFalse(any(v for _,v in release_plan(ready=True,dependency_ready=True,python=False)))
    def test_new_python_same_deps(self): self.assertFalse(dict(release_plan(ready=False,dependency_ready=True,python=True))['dependencies'])
    def test_activation(self):
        self.assertEqual(activation_plan(config_matches=True,active=True,healthy=True),'skip')
        self.assertEqual(activation_plan(config_matches=True,active=False,healthy=False),'start')
        self.assertEqual(activation_plan(config_matches=False,active=True,healthy=True),'restart')
        self.assertEqual(activation_plan(config_matches=True,active=True,healthy=False),'restart')
    def test_unapproved_repo(self):
        req=Deploy(slot='telegram',repo='https://github.com/evil/repo')
        with self.assertRaises(ValueError): authorize(req,{'telegram':{'enabled':True,'repos':[]}})
    def test_traversal(self):
        with self.assertRaises(ValueError): Deploy(slot='telegram',entry='x/../main.py')
    def test_reserved_env(self):
        req=Deploy(slot='telegram',repo='https://github.com/a/b',env={'LD_PRELOAD':'bad'})
        with self.assertRaises(ValueError): authorize(req,{'telegram':{'enabled':True,'repos':[req.repo],'env_keys':['LD_PRELOAD']}})
if __name__=='__main__': unittest.main()
