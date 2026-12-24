"""Fixture-only coverage of same-intent spawn reconciliation."""

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import shlex
import socket
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from codex_wake.cli import run


ADMISSIBLE = {'utc': {'lower': 1000, 'upper': 1001}}
EXPIRY = '2030-01-01T00:00:00Z'


class SpawnClockRearmTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        endpoint = root / 'native.sock'
        listener = self.enterContext(socket.socket(socket.AF_UNIX))
        listener.bind(str(endpoint))
        profiles = root / 'profiles.json'
        profiles.write_text(json.dumps({'version': 1, 'profiles': {'worker': {
            'cwd': str(root), 'app_server': f'unix://{endpoint}', 'codex_path': '/bin/true',
            'tmux_session': 'fixture', 'timeout': 1,
        }}}))
        self.argv = ['--wake-root', str(root), 'sessions', 'spawn', '--profiles', str(profiles),
                     '--profile', 'worker', '--intent', 'one-worker', '--name', 'worker',
                     '--task', 'Fixture only.', '--expires-at', EXPIRY, '--json']
        self.journal = root / 'lifecycle'
        self.clock = self.enterContext(patch('codex_wake.native_clock.snapshot',
                                            return_value={'utc': None}))
        self.native = self.enterContext(patch('codex_wake.native_protocol.native_request',
                                               side_effect=self.request))
        self.tmux = self.enterContext(patch('codex_wake.session_lifecycle.tmux_command',
                                            side_effect=self.tmux_command))
        attachment = {'pane_id': '%1'}
        self.enterContext(patch('codex_wake.sessions.observe', return_value={
            'complete': True, 'sessions': [{
                'thread_id': 'fixture-thread', 'attachments': [attachment],
                'cwd': str(root), 'runtime_state': 'idle',
                'can_accept_direct_input': True, 'active_flags': [],
            }],
        }))
        self.enterContext(patch('codex_wake.sessions.revalidate_attachment', return_value=True))
        self.enterContext(patch('codex_wake.native_delivery.native_evidence',
                                side_effect=self.delivery_evidence))

    def request(self, endpoint, codex, method, params, timeout):
        if method == 'thread/start':
            return {'thread': {'id': 'fixture-thread'}}
        if method == 'thread/name/set':
            return {}
        if method == 'thread/queue/add':
            self.submission = params['clientUserMessageId']
            return {'queuedSubmission': {'id': 'fixture-queue', **params}}
        if method == 'thread/queue/start':
            self.delivered = True
            return {}
        self.fail(f'Unexpected native request {method}')

    def delivery_evidence(self, target, task):
        if getattr(self, 'delivered', False):
            return {'client_message_id': self.submission, 'source': 'native_turn',
                    'execution': 'turn_completed'}, None
        return {'client_message_id': self.submission, 'source': 'native_queue'}, None

    def tmux_command(self, runtime, command, *args, **kwargs):
        return {'has-session': '', 'new-window': '@1\t%1', 'list-panes': '%1',
                'capture-pane': '\x1b[1m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m',
                'display-message': '2,0'}[command]

    def reconcile(self):
        output = StringIO()
        with redirect_stdout(output):
            code = run(self.argv)
        return code, json.loads(output.getvalue())

    def refuse(self):
        code, receipt = self.reconcile()
        self.assertEqual((code, receipt['state'], receipt['reason']),
                         (5, 'blocked', 'admissible_time_unavailable'))
        self.native.assert_not_called()
        self.tmux.assert_not_called()
        return receipt

    def test_launch_command_skips_the_interactive_update_prompt(self):
        self.clock.return_value = ADMISSIBLE
        code, receipt = self.reconcile()
        self.assertEqual((code, receipt['state']), (0, 'completed'))

        launches = [call.args for call in self.tmux.call_args_list if call.args[1] == 'new-window']
        self.assertEqual(len(launches), 1)
        launch = shlex.split(launches[0][-1])
        resume = launch.index('resume')
        override = launch[launch.index('-c', resume + 1) + 1] if '-c' in launch[resume + 1:] else None
        self.assertEqual(override, 'check_for_update_on_startup=false')
        self.assertEqual(launch[-3:], ['fixture-thread', '--remote', launches[0][0].app_server])

    def test_admissible_clock_rearms_the_same_intent_once(self):
        refused = self.refuse()
        self.clock.return_value = ADMISSIBLE
        code, completed = self.reconcile()
        self.assertEqual((code, completed['state']), (0, 'completed'))
        self.assertEqual(self.reconcile(), (code, completed))
        for field in ('intent_key', 'fingerprint', 'intent'):
            self.assertEqual(completed[field], refused[field])
        self.assertEqual(completed['intent']['expires_at'], EXPIRY)
        self.assertEqual(completed['history'][len(refused['history'])],
                         {'state': 'prepared', 'effect': None, 'reason': None})
        methods = [call.args[2] for call in self.native.call_args_list]
        for method in ('thread/start', 'thread/queue/add', 'thread/queue/start'):
            self.assertEqual(methods.count(method), 1)

    def test_continued_clock_failure_preserves_receipt_bytes(self):
        refused = self.refuse()
        path = next(self.journal.glob('*.json'))
        before = path.read_bytes()

        self.assertEqual(self.reconcile(), (5, refused))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.clock.call_count, 2)
        self.native.assert_not_called()
        self.tmux.assert_not_called()

    def test_clock_upper_bound_at_original_expiry_expires_without_effect(self):
        refused = self.refuse()
        self.clock.return_value = {'utc': {'lower': 1893455999, 'upper': 1893456000}}

        code, expired = self.reconcile()
        self.assertEqual((code, expired['state'], expired['reason']),
                         (5, 'expired', 'expiry_reached'))
        self.assertEqual(expired['intent'], refused['intent'])
        self.native.assert_not_called()
        self.tmux.assert_not_called()

    def test_other_refusals_and_effect_evidence_stay_held(self):
        refused = self.refuse()
        path = next(self.journal.glob('*.json'))
        self.clock.reset_mock(return_value=True)
        self.clock.return_value = ADMISSIBLE
        for changes in (
            {'reason': 'other_refusal'},
            {'state': 'uncertain'},
            {'thread_id': 'fixture-thread'},
            {'uncertain_effect': 'thread/start'},
            {'pane_id': '%1'},
            {'window_id': '@1'},
            {'attachment': {'pane_id': '%1'}},
            {'submission_id': 'fixture-submission'},
            {'queue_id': 'fixture-queue'},
            {'execution': {'execution': 'turn_completed'}},
            {'history': [*refused['history'], {'state': 'starting', 'effect': 'thread/start'}]},
        ):
            with self.subTest(changes=changes):
                held = refused | changes
                before = json.dumps(held, indent=2).encode()
                path.write_bytes(before)

                self.assertEqual(self.reconcile(), (5, held))
                self.assertEqual(path.read_bytes(), before)
        self.clock.assert_not_called()
        self.native.assert_not_called()
        self.tmux.assert_not_called()

    def test_clock_refusal_after_thread_start_stays_held(self):
        self.clock.side_effect = [ADMISSIBLE, {'utc': None}]
        code, receipt = self.reconcile()
        self.assertEqual((code, receipt['state'], receipt['reason'], receipt['thread_id']),
                         (5, 'blocked', 'admissible_time_unavailable', 'fixture-thread'))
        path = next(self.journal.glob('*.json'))
        before = path.read_bytes()
        self.clock.side_effect = None
        self.clock.return_value = ADMISSIBLE

        self.assertEqual(self.reconcile(), (code, receipt))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual([call.args[2] for call in self.native.call_args_list], ['thread/start'])
        self.assertEqual([call.args[1] for call in self.tmux.call_args_list], ['has-session'])
