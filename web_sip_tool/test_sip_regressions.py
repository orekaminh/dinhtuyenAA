"""Offline regression tests. The application copy creates its own temporary SQLite DB."""
from datetime import datetime
import importlib.util
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from unittest.mock import patch

from logic_core import generate_commands


class RoutingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        source = Path(__file__).with_name('SNOC2_RouteAA.py')
        target = Path(temp.name) / source.name
        shutil.copyfile(source, target)
        spec = importlib.util.spec_from_file_location('sip_test_app', target)
        cls.sip = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.sip)
        cls.sip.app.config['TESTING'] = True
        cls.sip.app.jinja_loader.searchpath = [str(source.parent / 'templates')]
        with cls.sip.app.app_context():
            db = cls.sip.db
            cls.addClassCleanup(db.engine.dispose)
            db.session.add(cls.sip.User(username='admin', password='dummy', must_change_password=False))
            db.session.commit()

    def setUp(self):
        guard = patch.object(self.sip.paramiko.SSHClient, 'connect', side_effect=AssertionError('Offline only'))
        guard.start()
        self.addCleanup(guard.stop)
        self.http = self.sip.app.test_client()
        with self.http.session_transaction() as session:
            session['_user_id'] = '1'
            session['_fresh'] = True
        self.client = self.sip.socketio.test_client(self.sip.app, flask_test_client=self.http)
        self.addCleanup(self.client.disconnect)

    def event(self, name, payload):
        self.client.emit(name, payload)
        return self.client.get_received()[-1]['args'][0]

    def test_templates(self):
        for url in ('/', '/uctt', '/a2p', '/history', '/admin/manage-users', '/change-password'):
            with self.subTest(url=url):
                self.assertEqual(200, self.http.get(url).status_code)

    def test_invalid_commands(self):
        for line in ['1900 HCM', '28381234567 delete', '918433694 delete HCM',
                     '918433694 route HCM HNI', '84 delete', '1382223334 IMS']:
            for mode in ('CONFIG', 'CHECK'):
                self.assertTrue(generate_commands(line, skip_errors=False, mode=mode)[0].startswith('#'), line)
        self.assertEqual([], generate_commands('28381234567 delete', allow_free_input=True))

    def test_duplicate_normalized_number(self):
        cmds = generate_commands('02838123456 HCM\n842838123456 delete', skip_errors=False)
        self.assertIn('Trùng', cmds[1])
        result = self.event('run_check_automation', {
            'job_id': 'duplicate', 'input': '19001234\n19001234 HCM'})
        self.assertFalse(result['ok'])

    def test_preview(self):
        result = self.event('generate_config_preview', {'input':'2838123456 HCM', 'request_id':'demo'})
        self.assertEqual('demo', result['request_id'])
        self.assertIn('RC=742,', result['commands'])

    def test_bad_nodes_never_default_to_both(self):
        for nodes in ([], None, ['wrong'], ['TSSE2C', 'TSSE2C'], ['TSSE2D', 'bad']):
            result = self.event('execute_config_ssh', {
                'job_id':'bad-nodes', 'commands':'ANBSE:B=204-19001234;', 'target_nodes':nodes})
            self.assertFalse(result['ok'])
            self.assertIn('node',result['error'])

    def test_write_response(self):
        for bad in ('NOT EXECUTED', 'COMMAND NOT EXECUTED', 'NOT ACCEPTED\nEXECUTED',
                    'FUNCTION BUSY\n<', 'FAULT CODE 38', 'COMMAND NOT EXECUTED\n<', '<'):
            self.assertFalse(self.sip._mml_done(bad))
        for ok in ('EXECUTED', '\r\nCOMMAND EXECUTED\r\n<', 'COMMAND EXECUTED.\r\n'):
            self.assertTrue(self.sip._mml_done(ok))

    def test_ambiguous_route(self):
        for reply in ('', 'ANBSP:B=36-918433694;\n<', '36-918433694 F=500\n  36-918433695 F=500,RC=703',
                      '36-9184336940 F=500,RC=742', 'NOT ACCEPTED\nNO DATA EXIST'):
            self.assertEqual('error', self.sip._parse_anbsp_output(reply, '36-918433694')['status'])
        self.assertEqual('no_data', self.sip._parse_anbsp_output('NO DATA EXIST', '36-918433694')['status'])

    def test_nearest_parent(self):
        result = self.sip._parse_anbsp_output('36-91 F=500,RC=703\n  36-918 F=500,RC=607', '36-918433694')
        self.assertEqual('inherited', result['status'])
        self.assertIn('RC=607', result['desc'])

    def test_rc_group(self):
        states = {'115':dict(op='sip'), '1155':dict(op='sip'), '1157':dict(op='analog')}
        with self.assertRaises(ValueError):
            self.sip._uctt_group_state(states)
        self.assertFalse(self.event('run_uctt_check', {'job_id':'invalid-rc','rc':'112'})['sync_ok'])

    def test_rc_incomplete(self):
        for reply in ('<', 'CSCF', 'NOT ACCEPTED\n<', 'TSN CSCF\n<'):
            with self.assertRaises(ValueError):
                self.sip._uctt_state(reply,'empty')
        self.assertEqual('sip',self.sip._uctt_state('R=CSCF2CO\n<','normal'))
        self.assertEqual('empty',self.sip._uctt_state('NO DATA EXIST\n<','empty'))

    def test_error_before_prompt(self):
        with patch.object(self.sip, '_uctt_read', return_value='NOT EXECUTED\n<'), \
                patch.object(self.sip, '_uctt_log'):
            self.assertFalse(self.sip._uctt_send_and_wait(
                unittest.mock.Mock(), 'test', 'cmd', '<', threading.Event(), 'test'))

    def test_a2p_rebalance_preserves_requested_numbers(self):
        plan = self.sip._a2p_analyze(['911','912'], [], {'911':'Unknown','313':'Unknown','925':'Unknown'})
        self.assertEqual(['925'],plan['rebalanced'])
        self.assertEqual(['912'],plan['final_add'])

    def test_a2p_incomplete_scan(self):
        row = 'NAT  912345678 RESTRICT : FINAL RESULT\n'
        for response in ('', '<', row, row + 'NOT EXECUTED\n<', row + 'NAT 9999\nEND'):
            with self.assertRaises(ValueError):
                self.sip._a2p_checked_blocklist(response)
        self.assertEqual(['912345678'],self.sip._a2p_checked_blocklist(row + 'COMMAND EXECUTED\n<'))

    def test_a2p_input(self):
        self.assertEqual(['912345678'], self.sip._a2p_parse_input('+84 912.345.678\n0912345678'))
        plan = self.event('run_a2p_analyze', {'request_id':'a','add_text':'0912\nbad'})
        self.assertEqual('a',plan['request_id'])
        self.assertIn('dòng 2',plan['error'])

    def test_a2p_overlap_not_all_safe(self):
        plan = self.event('run_a2p_analyze', {'add_text':'912', 'del_text':'912'})
        self.assertFalse(plan['all_safe'])
        self.assertFalse(plan['can_execute'])

    def test_a2p_plan_changed(self):
        result = self.event('execute_a2p', {
            'job_id':'outdated', 'add_text':'912', 'final_add':['913'], 'final_del':[]})
        self.assertFalse(result['ok'])

    def test_expired_plan(self):
        with patch.dict(self.sip.a2p_last_scan, epoch=None):
            result = self.event('execute_a2p', {
                'job_id': 'expired-plan', 'add_text': '912', 'final_add': ['912'], 'final_del': []})
        self.assertFalse(result['ok'])
        self.assertIn('đã cũ', result['error'])

    def test_audit_failure_preserves_success(self):
        with patch.object(self.sip.db.session, 'commit', side_effect=RuntimeError('test')), \
                self.assertLogs(self.sip.app.logger, level='ERROR'):
            warning = self.sip._save_action('demo', 'test')
        self.assertIn('đã thực thi', warning)

    def test_last_second_of_day(self):
        with self.sip.app.app_context():
            self.sip.db.session.add(self.sip.ActionLog(username='demo',commands='test',
                timestamp=datetime(2026, 1, 10, 23, 59, 59, 987654)))
            self.sip.db.session.commit()
            query = self.sip._build_history_query({'start_date':'2026-01-10','end_date':'2026-01-10',
                                                    'q':'demo','type':'route'})
            self.assertEqual(1,query.count())


if __name__ == '__main__':
    unittest.main()
