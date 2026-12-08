import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import time
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import test_mc_instances as fixture
import mc_console
import mc_instances as m
import mc_settings

loader=importlib.machinery.SourceFileLoader('root_mc_admin',str(Path(__file__).resolve().parents[1]/'ops/adaptive-mc-admin'))
spec=importlib.util.spec_from_loader(loader.name,loader)
admin=importlib.util.module_from_spec(spec);loader.exec_module(admin)

class FirewallTests(unittest.TestCase):
    ident='a'*32
    tag='AdaptiveDeploy-MC-'+ident
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.rows=[];self.calls=[]
        self.real_open=os.open
        def lock(path,*args,**kwargs):
            if str(path)=='/run/adaptive-mc-firewall.lock':path=str(Path(self.tmp.name)/'lock')
            return self.real_open(path,*args,**kwargs)
        for name,value in [('read_config',lambda:{'enabled':True,'bind_address':'0.0.0.0','port_min':25565,'port_max':25575}),('run',self.fake_run)]:
            p=patch.object(admin,name,value);p.start();self.addCleanup(p.stop)
        p=patch.object(admin.os,'open',side_effect=lock);p.start();self.addCleanup(p.stop)
    def fake_run(self,args,timeout=20):
        self.calls.append(args)
        if args[1:]==['status','numbered']:
            return 'Status: active\n\n'+ '\n'.join(f'[ {i}] {p}/tcp'+(' (v6)' if f==6 else '')+' '*10+'ALLOW IN    Anywhere'+(' (v6)' if f==6 else '')+(f' # {tag}' if tag else '') for i,(p,f,tag) in enumerate(self.rows,1))+'\n'
        if args[1]=='allow':
            p=int(args[2].split('/')[0]);self.rows.extend([(p,4,args[-1]),(p,6,args[-1])]);return ''
        if args[1:3]==['--force','delete']:
            f=6 if '::/0' in args else 4;p=int(args[-1]);self.rows=[r for r in self.rows if r[:2]!=(p,f)];return ''
        raise AssertionError(args)
    def test_create_idempotent_and_delete_both_families(self):
        self.rows=[(22,4,'')]
        self.assertEqual(admin.firewall('add',25566,self.ident),'added')
        self.assertEqual(admin.firewall('add',25566,self.ident),'existing')
        self.assertEqual(admin.firewall('remove',25566,self.ident),'removed')
        self.assertEqual(admin.firewall('remove',25566,self.ident),'absent')
        self.assertEqual(self.rows,[(22,4,'')])
    def test_manual_rule_is_not_claimed_or_deleted(self):
        self.rows=[(25566,4,''),(25566,6,'manual')]
        self.assertEqual(admin.firewall('add',25566,self.ident),'external')
        self.assertEqual(admin.firewall('remove',25566,self.ident),'absent')
        self.assertTrue(all(c[1:]==['status','numbered'] for c in self.calls))
    def test_remove_owned_only_when_other_family_is_manual(self):
        self.rows=[(25566,4,'manual'),(25566,6,self.tag)]
        self.assertEqual(admin.firewall('remove',25566,self.ident),'removed')
        self.assertEqual(self.rows,[(25566,4,'manual')])
    def test_root_policy_and_uuid(self):
        for a,p,i in [('add',22,self.ident),('add',25566,'wrong'),('bogus',25566,self.ident)]:
            with self.assertRaises(ValueError):admin.firewall(a,p,i)
        self.assertEqual(self.calls,[])
    def test_logs_only_selected_units(self):
        with patch.object(admin,'run',return_value=json.dumps({'MESSAGE':'hello','__REALTIME_TIMESTAMP':'1000000'})) as run:
            self.assertEqual(admin.logs('minecraft-01',1),[{'time':1000,'message':'hello'}])
            cmd=run.call_args.args[0];self.assertIn('adaptive-mc-build@minecraft-01.service',cmd);self.assertIn('adaptive-mc-run@minecraft-01.service',cmd)
        with self.assertRaises(ValueError):admin.logs('telegram',1)

class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name);(self.root/'data').mkdir()
        self.props=self.root/'data'/'server.properties'
        self.props.write_bytes(b'white-list=true\nview-distance=10\nserver-port=25566\nmanagement-server-secret=abc\ncustom.key=keep\\:me\nmotd=hello\\u0020world\n')
    def test_roundtrip_and_reserved_values(self):
        mc_settings.apply(self.root,{'white-list':'false','view-distance':'12','motd':'Україна = 😀'})
        v=mc_settings.properties(self.root);self.assertEqual(v['motd'],'Україна = 😀');self.assertEqual(v['custom.key'],'keep:me');self.assertEqual(v['server-port'],'25566');self.assertEqual(v['online-mode'],'true');self.assertEqual(v['white-list'],'false');self.assertEqual(v['view-distance'],'12')
        self.assertIsNone(mc_settings.public_properties(self.root)['management-server-secret'])
    def test_protected_settings_and_invalid_values(self):
        for values in [{'server-port':'22'},{'online-mode':'false'},{'enable-rcon':'true'},{'view-distance':'100'},{'motd':'a\nserver-port=22'},{'level-name':'../../escape'}]:
            with self.assertRaises(ValueError):mc_settings.validate(values)
    def test_no_symlink_read(self):
        self.props.unlink();self.props.symlink_to('/etc/passwd')
        with self.assertRaises(OSError):mc_settings.properties(self.root)
    def test_whitelist(self):
        (self.root/'data'/'whitelist.json').write_text('[{"name":"Player_1"},{"name":"bad name"},{"name":"Player_1"}]')
        self.assertEqual(mc_settings.whitelist(self.root),['Player_1'])

class ConsoleTests(unittest.TestCase):
    def test_attach_stdin_in_child_process(self):
        with tempfile.TemporaryDirectory() as d:
            script=('import mc_console,sys; from pathlib import Path; '
                    'mc_console.directory=lambda slot:Path(sys.argv[1]); '
                    'mc_console.attach_stdin("minecraft-01"); '
                    'print(sys.stdin.readline().rstrip(),flush=True)')
            child=subprocess.Popen([sys.executable,'-c',script,d],stdout=subprocess.PIPE,text=True)
            try:
                with patch.object(mc_console,'directory',return_value=Path(d)):
                    deadline=time.monotonic()+3
                    while True:
                        try:mc_console.send('minecraft-01','list');break
                        except OSError:
                            if time.monotonic()>=deadline:raise
                            time.sleep(.02)
                self.assertEqual(child.communicate(timeout=3)[0].strip(),'list')
            finally:
                if child.poll() is None:child.kill();child.communicate()

    def test_fifo_command_and_validation(self):
        with tempfile.TemporaryDirectory() as d,patch.object(mc_console,'directory',return_value=Path(d)):
            fifo=Path(d)/'console.fifo';os.mkfifo(fifo,0o660);fd=os.open(fifo,os.O_RDWR|os.O_NONBLOCK)
            try:
                mc_console.send('minecraft-01','/whitelist add Player_1');self.assertEqual(os.read(fd,1024),b'whitelist add Player_1\n')
                for command in ('list\nstop','stop','minecraft:stop','/','é'*600):
                    with self.assertRaises(ValueError):mc_console.send('minecraft-01',command)
            finally:os.close(fd)
            fifo.unlink();fifo.symlink_to('/etc/passwd')
            with self.assertRaises(ValueError):mc_console.send('minecraft-01','list')

# Reuse fixture but do not inherit all tests, to keep count meaningful.
class ApiTests(unittest.TestCase):
    setUp=fixture.InstanceTests.setUp
    create=fixture.InstanceTests.create
    def test_specific_routes_not_shadowed_and_cross_instance(self):
        ident=self.create().json()['id'];slot=m.SLOTS[0];m.working.clear();m.update(slot,ready=True)
        with patch.object(m,'active',return_value=True),patch.object(m.mc_console,'send') as send:
            response=self.client.post(f'/minecraft/instances/{ident}/command',json={'command':'list'})
            self.assertEqual(response.status_code,200,response.text);send.assert_called_once_with(slot,'list')
            self.assertEqual(self.client.post('/minecraft/instances/'+'f'*32+'/command',json={'command':'list'}).status_code,404)
        with patch.object(m,'admin_helper',return_value=[]) as helper:
            self.assertEqual(self.client.get(f'/minecraft/instances/{ident}/logs').status_code,200);self.assertEqual(helper.call_args.args[:2],('logs',slot))
        with patch.object(m,'ctl') as ctl:
            response=self.client.post(f'/minecraft/instances/{ident}/settings',json={'values':{'white-list':'false'}})
            self.assertEqual(response.status_code,200,response.text);ctl.assert_called_once_with(slot,'settings','start')
        with patch.object(m,'state',return_value='active'):
            self.assertEqual(self.client.post(f'/minecraft/instances/{ident}/settings',json={'values':{'white-list':'false'}}).status_code,409)

    def test_firewall_cleanup_failure_preserves_instance(self):
        ident=self.create().json()['id'];slot=m.SLOTS[0]
        with patch.object(m,'ctl') as ctl,patch.object(m,'admin_helper',side_effect=ValueError('Firewall unavailable')):
            m.run_job(slot,'delete')
        self.assertEqual(m.record(slot)['id'],ident);self.assertEqual(m.record(slot)['status'],'failed')
        ctl.assert_called_once_with(slot,'run','stop')

    def test_health_failure_does_not_open_firewall(self):
        self.create();slot=m.SLOTS[0];m.update(slot,ready=True,java_major=21)
        with patch.object(m,'ensure_java',return_value=('/usr/bin/java',False)),patch.object(m,'ctl') as ctl,patch.object(m,'check_ready',side_effect=ValueError('health check failed')),patch.object(m,'admin_helper') as helper:
            m.run_job(slot,'start')
        helper.assert_not_called();self.assertEqual(m.record(slot)['status'],'failed')
        self.assertEqual(ctl.call_args.args,(slot,'run','stop'))
