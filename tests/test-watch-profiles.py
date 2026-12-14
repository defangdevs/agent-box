#!/usr/bin/env python3
"""Named watches through the real CLI, settings routes, and signed ingress."""
import hashlib
import hmac
import http.client
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
from unittest.mock import patch
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse

REPO = Path(__file__).resolve().parent.parent
WEBHOOK = Path(sys.argv.pop(1)).resolve()
DAEMON = REPO / 'tests/golden/web/payloads/agent-box-settings/bin/agent-box-settings'


class Watches(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / 'state'
        self.state.mkdir()
        self.profiles = self.root / '.config/agent-box/profiles'
        self.profiles.mkdir(parents=True)
        for name in ('triage', 'debugger'):
            (self.profiles / (name + '.env')).write_text('HARNESS=claude\n')
        self.env = dict(os.environ, HOME=str(self.root),
                        LOCAL_WEBHOOK_STATE_DIR=str(self.state),
                        LOCAL_WEBHOOK_SESSION='test', LOCAL_WEBHOOK_PORT='0',
                        AGENT_BOX_WEBHOOK_SCRIPT=str(WEBHOOK),
                        AGENT_BOX_ENVSTORE_BIN='false',
                        AGENT_BOX_SESSION_BIN='false',
                        AGENT_BOX_SETTINGS_ENV_FILE=str(self.root / 'env'),
                        AGENT_BOX_SETTINGS_USER='agent',
                        AGENT_BOX_SETTINGS_PORT='0',
                        AGENT_BOX_WEBHOOK_STATE_DIR=str(self.state),
                        AGENT_BOX_WEBHOOK_PYTHON=sys.executable,
                        AGENT_BOX_PROFILES_DIR=str(self.profiles))
        for key in ('CODEX_THREAD_ID', 'CODEX_SESSION_ID', 'LOCAL_WEBHOOK_SPAWN_CONFIG',
                    'AGENT_BOX_HOOK_PROFILE', 'LOCAL_WEBHOOK_SELF'):
            self.env.pop(key, None)
        src = REPO / 'modules/src'
        spawn = (src / 'webhook-spawn.sh').read_text()
        spawn = re.sub(r'@@include:([^@]+)@@',
                       lambda m: (src / m[1]).read_text(), spawn)
        self.spawn = self.root / 'spawn'
        self.spawn.write_text('#!' + shutil.which('bash') + '\n' + spawn)
        self.spawn.chmod(0o700)
        self.env['AGENT_BOX_HOOK_SPAWN_CMD'] = str(self.spawn)
        saved = dict(os.environ)
        os.environ.clear()
        os.environ.update(self.env)
        try:
            loader = importlib.machinery.SourceFileLoader('watch_settings', str(DAEMON))
            spec = importlib.util.spec_from_loader(loader.name, loader)
            self.d = importlib.util.module_from_spec(spec)
            loader.exec_module(self.d)
        finally:
            os.environ.clear()
            os.environ.update(saved)
        self.d.HOOK_SPAWN_CMD = str(self.spawn)
        self.d.PROFILES_DIR = str(self.profiles)
        self.d.WEBHOOK_PYTHON = sys.executable
        self.d.WEBHOOK_SCRIPT = str(WEBHOOK)
        self.server = self.d.make_server()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def cli(self, *args):
        return subprocess.run(['bash', str(REPO / 'modules/src/webhook-cli.sh'), *args],
                              env=self.env, capture_output=True, text=True, timeout=15)

    def subscribe(self, name, profile, events):
        # Name before topic catches the wrapper mistaking its value for a topic.
        p = self.cli('subscribe', '--name', name, 'owner/repo', '--deliver-to',
                     'subagent', '--profile', profile, '--when', json.dumps(events))
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)

    def entries(self):
        return json.loads((self.state / 'filter.dispatch.json').read_text())['topics']

    def post(self, route, **fields):
        c = http.client.HTTPConnection(*self.server.server_address, timeout=15)
        try:
            c.request('POST', self.d.BASE + '/webhooks/' + route,
                      urllib.parse.urlencode(fields),
                      {'Content-Type': 'application/x-www-form-urlencoded'})
            r = c.getresponse()
            r.read()
            self.assertEqual(r.status, 303)
            return r.getheader('Location')
        finally:
            c.close()

    def test_cli_identity_preview_and_policy(self):
        self.subscribe('issues', 'triage', self.d.WATCH_EVENTS['issues'][1])
        self.subscribe('ci', 'debugger', self.d.WATCH_EVENTS['ci'][1])
        self.assertEqual(len(self.entries()), 2)
        for name, profile in [('issues', 'triage'), ('ci', 'debugger')]:
            p = subprocess.run([str(self.spawn), '--resolved-profile',
                                'github:owner/repo', '', name], env=self.env,
                               capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(p.stdout)['profile'], profile)
        with patch.dict(os.environ, self.env, clear=True):
            stamp = self.d.hook_args_stamp()
            for name, profile in [('issues', 'triage'), ('ci', 'debugger')]:
                self.assertEqual(self.d.hook_resolved_profile(
                    'github:owner/repo', '', stamp, name), (profile, ()))
            (self.profiles / 'debugger.env').unlink()
            self.assertEqual(self.d.hook_resolved_profile(
                'github:owner/repo', '', self.d.hook_args_stamp(), 'ci'),
                ('', ('debugger',)))
        p = self.cli('ls')
        names = [e['name'] for e in json.loads(p.stdout)['dispatch']['topics']]
        self.assertEqual(names, ['issues', 'ci'])
        self.subscribe('', 'triage', self.d.WATCH_EVENTS['issues'][1])
        before = self.entries()[:2]
        policy = self.root / 'policy.json'
        rule = {'path': 'event', 'in': ['pull_request']}
        policy.write_text(json.dumps({'github:owner/repo': {'when': rule}}))
        subprocess.run(['bash', str(REPO / 'modules/src/webhook-policy-apply.sh')],
                       env=dict(self.env, AGENT_BOX_WEBHOOK_POLICY_FILE=str(policy)),
                       capture_output=True, check=True)
        self.assertEqual(self.entries()[:2], before)
        self.assertEqual(self.entries()[2]['include'], rule)
        p = self.cli('unsubscribe', 'owner/repo', '--deliver-to', 'subagent')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(self.entries()), 2)
        p = self.cli('unsubscribe', 'owner/repo', '--name', 'issues',
                     '--deliver-to', 'subagent')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([e['name'] for e in self.entries()], ['ci'])

    def test_http_create_edit_delete_and_invalid_inputs(self):
        for name, events, profile in [('issues', 'issues', 'triage'),
                                      ('ci', 'ci', 'debugger')]:
            self.assertIn('webhook_saved', self.post(
                'save', mode='create', topic='owner/repo', watch_name=name,
                profile=profile, events=events))
        first = self.entries()[0]
        self.assertIn('webhook_saved', self.post(
            'save', mode='edit', topic='owner/repo', watch_name='ci',
            profile='triage', events='reviews', note='review this'))
        self.assertEqual(self.entries()[0], first)
        self.assertEqual(self.entries()[1]['spawnConfig']['profile'], 'triage')
        before = self.entries()
        for fields in [dict(profile='missing'), dict(watch_name='../bad'),
                       dict(events='custom', include='{}'),
                       dict(events='custom', include='{bad'),
                       dict(events='custom', include='{"path":"event","nope":[]}'),
                       dict(mode='create')]:
            data = dict(mode='edit', topic='owner/repo', watch_name='ci',
                        profile='debugger', events='ci')
            data.update(fields)
            self.assertIn('webhook_invalid', self.post('save', **data))
            self.assertEqual(self.entries(), before)
        self.assertIn('webhook_deleted', self.post(
            'unsubscribe', topic='github:owner/repo', watch_name='ci',
            key='agent', dispatch='1'))
        self.assertEqual(self.entries(), [first])

    def test_email_settings_share_cli_and_preserve_the_acceptance_boundary(self):
        address = 'agent+github@box.test'
        route = {'purpose': '<script>untrusted label</script>', 'profile': 'triage',
                 'batchSeconds': 120, 'enabled': True}
        listing = {'user': 'agent', 'domains': ['box.test'], 'addresses': {address: route}}
        with patch.object(self.d.os.path, 'isfile', return_value=True), \
                patch.object(self.d, 'email_cli', return_value=subprocess.CompletedProcess(
                    [], 0, stdout=json.dumps(listing))) as cli:
            markup = self.d.render_email_addresses()
            self.assertIn('agent+github@box.test', markup)
            self.assertIn('&lt;script&gt;', markup)
            self.assertNotIn('<script>untrusted', markup)
            self.assertIn('value="120"', markup)
            self.assertIn('Disable reception', markup)
            cli.assert_called_once_with(['list'])

        def post_email(action, fields, origin=None):
            connection = http.client.HTTPConnection(*self.server.server_address, timeout=15)
            headers = {'Content-Type': 'application/x-www-form-urlencoded'}
            if origin:
                headers['Origin'] = origin
            try:
                connection.request('POST', self.d.BASE + '/email/' + action,
                                   urllib.parse.urlencode(fields), headers)
                response = connection.getresponse()
                response.read()
                return response.status, response.getheader('Location')
            finally:
                connection.close()

        fields = {'address': address, 'purpose': 'GitHub notifications', 'profile': 'triage', 'batch_seconds': '120'}
        with patch.object(self.d, 'email_cli', return_value=subprocess.CompletedProcess([], 0)) as cli:
            status, location = post_email('set', fields)
            self.assertEqual(status, 303)
            self.assertIn('email_saved', location)
            cli.assert_called_once_with(['set', address, '--purpose', 'GitHub notifications',
                                         '--profile', 'triage', '--batch-seconds', '120'])
            cli.reset_mock()
            self.assertEqual(post_email('disable', {'address': address})[0], 303)
            cli.assert_called_once_with(['disable', address])
            cli.reset_mock()
            self.assertEqual(post_email('set', fields, 'https://evil.example')[0], 403)
            cli.assert_not_called()
        self.assertFalse(self.d.webhook_save({'topic': ['email:' + address], 'watch_name': ['email-address']}))

    def test_unnamed_profile_edit_preserves_policy_and_other_spawn_config(self):
        self.subscribe('', 'triage', self.d.WATCH_EVENTS['issues'][1])
        p = self.cli('subscribe', 'owner/repo', '--deliver-to', 'subagent',
                     '--spawn-config', 'profile=triage', '--spawn-config', 'extra=keep',
                     '--when', json.dumps(self.d.WATCH_EVENTS['issues'][1]))
        self.assertEqual(p.returncode, 0, p.stderr)
        before = self.entries()[0]
        self.assertIn('webhook_saved', self.post(
            'save', mode='profile', topic='owner/repo', watch_name='', profile='debugger'))
        entry = self.entries()[0]
        self.assertEqual(entry['include'], before['include'])
        self.assertEqual(entry['spawnConfig'], {'profile': 'debugger', 'extra': 'keep'})
        self.assertIn('webhook_saved', self.post(
            'save', mode='profile', topic='owner/repo', watch_name='', profile=''))
        self.assertEqual(self.entries()[0]['spawnConfig'], {'extra': 'keep'})

    def test_cross_origin_save_is_rejected(self):
        c = http.client.HTTPConnection(*self.server.server_address, timeout=15)
        try:
            c.request('POST', self.d.BASE + '/webhooks/save',
                      urllib.parse.urlencode(dict(mode='create', topic='owner/repo',
                                                 watch_name='bad', events='issues')),
                      {'Content-Type': 'application/x-www-form-urlencoded',
                       'Sec-Fetch-Site': 'cross-site'})
            r = c.getresponse()
            r.read()
            self.assertEqual(r.status, 403)
            self.assertFalse((self.state / 'filter.dispatch.json').exists())
        finally:
            c.close()

    def test_panel_identity_and_missing_profile(self):
        self.subscribe('issues', 'triage', self.d.WATCH_EVENTS['issues'][1])
        self.subscribe('ci', 'debugger', self.d.WATCH_EVENTS['ci'][1])
        calls = []
        def preview(topic, note, stamp, name=''):
            calls.append(name)
            return ('triage', ()) if name == 'issues' else ('', ('debugger',))
        self.d.hook_resolved_profile = preview
        self.d.hook_preamble = lambda *args: 'fixture prompt'
        markup = self.d.render_webhooks(self.entries())
        self.assertIn('github:owner/repo / issues', markup)
        self.assertIn('github:owner/repo / ci', markup)
        self.assertIn('name="watch_name" value="ci"', markup)
        self.assertIn('watch-github:owner/repo#issues', markup)
        self.assertIn('watch-github:owner/repo#ci', markup)
        self.assertIn('debugger&#x27; not found', markup)
        self.assertEqual(calls, ['issues', 'ci'])
        self.assertEqual(self.d.profile_usage(self.entries()),
                         {'triage': ['github:owner/repo / issues']})
        markup = self.d.render_watch_editor(dict(self.entries()[0], note='</textarea><script>'))
        self.assertNotIn('</textarea><script>', markup)

    def test_signed_events_select_distinct_profiles(self):
        self.subscribe('issues', 'triage', self.d.WATCH_EVENTS['issues'][1])
        self.subscribe('ci', 'debugger', self.d.WATCH_EVENTS['ci'][1])
        # Real receiver + signed HTTP + real dispatch, with only session launch
        # replaced by a recorder. No live watches or agent sessions are touched.
        (self.state / 'github.secret').write_text('fixture-secret')
        (self.state / 'sources.json').write_text(json.dumps({
            'defaultSource': 'github', 'sources': {'github': {'secretFile': 'github.secret'}}}))
        output = self.root / 'launches'
        recorder = self.root / 'record.py'
        recorder.write_text('#!' + sys.executable + '\nimport os,sys\n'
                            'sys.stdin.read()\n'
                            'with open(' + repr(str(output)) + ', "a") as f:\n'
                            ' f.write(os.environ["LOCAL_WEBHOOK_SPAWN_CONFIG"] + "\\n")\n')
        recorder.chmod(0o700)
        sock = self.root / 'ingress.sock'
        log = open(self.root / 'receiver.log', 'w+')
        self.addCleanup(log.close)
        proc = subprocess.Popen([sys.executable, str(WEBHOOK)],
                                env=dict(self.env, LOCAL_WEBHOOK_RECEIVER_ONLY='1',
                                         LOCAL_WEBHOOK_HTTP_SOCK=str(sock),
                                         LOCAL_WEBHOOK_SPAWN_CMD=str(recorder)),
                                stdout=log, stderr=log)
        def stop():
            proc.terminate()
            proc.wait(timeout=10)
        self.addCleanup(stop)
        deadline = time.monotonic() + 10
        while not sock.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertTrue(sock.exists())
        for event, more in [('issues', {'action': 'opened', 'issue': {'number': 1, 'title': 'new'}}),
                            ('workflow_run', {'action': 'completed', 'workflow_run': {
                                'id': 2, 'conclusion': 'failure', 'head_branch': 'fix'}})]:
            payload = {'repository': {'full_name': 'owner/repo'}, 'sender': {'login': 'human'}}
            payload.update(more)
            body = json.dumps(payload).encode()
            conn = http.client.HTTPConnection('localhost')
            conn.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            conn.sock.connect(str(sock))
            conn.request('POST', '/github', body, {
                'Content-Type': 'application/json', 'X-GitHub-Event': event,
                'X-Hub-Signature-256': 'sha256=' + hmac.new(
                    b'fixture-secret', body, hashlib.sha256).hexdigest()})
            response = conn.getresponse()
            self.assertEqual(response.status, 200, response.read())
            conn.close()
        deadline = time.monotonic() + 15
        launches = []
        while time.monotonic() < deadline:
            if output.exists():
                launches = [json.loads(s)['profile'] for s in output.read_text().splitlines()]
            if len(launches) == 2:
                break
            time.sleep(.1)
        log.flush()
        self.assertCountEqual(launches, ['triage', 'debugger'],
                              (self.root / 'receiver.log').read_text())


    def test_seeded_hook_claim_keeps_ci_the_box_triggered(self):
        # PR #1041: a hook session pushed a fix, and the red run on that push
        # reached a fresh session instead of it. GitHub names the pusher as a
        # CI run's sender, and the seed muted "@self" outright, so the owner
        # neither received its own CI nor claimed it. The seed must drop only
        # the box's DIRECT echoes (its comments, pushes), never its CI.
        sha = 'a' * 40
        cases = [({'sha': sha, 'branch': 'fix'}, 'check_run', {
                      'action': 'completed', 'check_run': {
                          'conclusion': 'failure', 'head_sha': sha,
                          'check_suite': {'head_branch': 'fix'}}}, True),
                 ({'number': 7}, 'issue_comment', {
                      'action': 'created', 'issue': {'number': 7}}, False)]
        for meta, event, payload, self_claimed in cases:
            env = dict(self.env, LOCAL_WEBHOOK_SELF='Box-Bot',
                       LOCAL_WEBHOOK_SPAWN_SOURCE='github',
                       LOCAL_WEBHOOK_SPAWN_KEY='owner/repo',
                       LOCAL_WEBHOOK_SPAWN_EVENT=event,
                       LOCAL_WEBHOOK_SPAWN_META=json.dumps(meta))
            for f in self.state.glob('filter.*-hook-*.json'):
                f.unlink()
            # The launch itself fails (AGENT_BOX_SESSION_BIN=false); the seed
            # is written before it, and the seed is what is under test.
            subprocess.run([str(self.spawn)], env=env, input='[UNTRUSTED] event\n',
                           capture_output=True, text=True, timeout=30)
            seeded = list(self.state.glob('filter.*-hook-owner-repo-*.json'))
            self.assertEqual(len(seeded), 1, seeded)
            entry = json.loads(seeded[0].read_text())['topics'][0]
            self.assertNotIn('ignoreSenders', entry)
            probe = ('import importlib.machinery as m, json, sys\n'
                     'w = m.SourceFileLoader("w", sys.argv[1]).load_module()\n'
                     'print(json.dumps([w.filter_claims(sys.argv[2], "github", "owner/repo",'
                     ' s, sys.argv[3], dict(json.loads(sys.argv[4]), sender={"login": s}))'
                     ' for s in ("box-bot", "human")]))\n')
            got = subprocess.run(
                [sys.executable, '-c', probe, str(WEBHOOK), str(seeded[0]), event,
                 json.dumps(payload)],
                env=env, capture_output=True, text=True, check=True).stdout
            self.assertEqual(json.loads(got), [self_claimed, True], (event, got))

    def test_seed_reads_self_env_without_sed_on_path(self):
        # The receiver's PATH has jq and coreutils but no sed. The seed must
        # still learn the box's login from self.env, or it silently drops the
        # direct-echo exclude. A failing sed shim stands in for its absence.
        shim = self.root / 'shim'
        shim.mkdir()
        (shim / 'sed').write_text('#!/bin/sh\nexit 127\n')
        (shim / 'sed').chmod(0o700)
        (self.state / 'self.env').write_text('LOCAL_WEBHOOK_SELF=Box-Bot\n')
        env = dict(self.env, PATH=str(shim) + os.pathsep + self.env['PATH'],
                   LOCAL_WEBHOOK_SPAWN_SOURCE='github',
                   LOCAL_WEBHOOK_SPAWN_KEY='owner/repo',
                   LOCAL_WEBHOOK_SPAWN_EVENT='issue_comment',
                   LOCAL_WEBHOOK_SPAWN_META=json.dumps({'number': 7}))
        subprocess.run([str(self.spawn)], env=env, input='[UNTRUSTED] event\n',
                       capture_output=True, text=True, timeout=30)
        seeded = list(self.state.glob('filter.*-hook-owner-repo-*.json'))
        self.assertEqual(len(seeded), 1, seeded)
        entry = json.loads(seeded[0].read_text())['topics'][0]
        self.assertIn('box-bot', json.dumps(entry.get('exclude')))

    def test_claude_daemon_conversation_cannot_take_session_events(self):
        # A Claude Remote Control daemon conversation has no channel: its
        # session subscription would drop every event, and its claim would
        # still brake the standing watch (PR #1051's review reached nobody).
        sessions = self.root / '.config/agent-box/sessions.json'
        sessions.write_text(json.dumps({'sessions': {
            'rc': {'agent': 'claude', 'remoteControlDaemon': True},
            'old': {'agent': 'claude', 'remoteControlServer': True},
            'tui': {'agent': 'claude', 'remoteControlDaemon': False}}}))
        user = subprocess.run(['id', '-un'], capture_output=True, text=True,
                              check=True).stdout.strip()
        args = ['subscribe', 'owner/repo', '--note', 'n', '--claim', '7',
                '--events', 'actionable']
        def run(session, *extra, delivery=None):
            env = dict(self.env, LOCAL_WEBHOOK_SESSION=user + '-' + session)
            env.pop('LOCAL_WEBHOOK_CLAUDE_DELIVERY', None)
            if delivery:
                env['LOCAL_WEBHOOK_CLAUDE_DELIVERY'] = delivery
            return subprocess.run(['bash', str(REPO / 'modules/src/webhook-cli.sh'),
                                   *extra], env=env, capture_output=True,
                                  text=True, timeout=15)
        p = run('rc', *args)
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn('Remote Control daemon', p.stderr)
        self.assertFalse((self.state / ('filter.%s-rc.json' % user)).exists())
        p = run('old', *args)
        self.assertEqual(p.returncode, 2, p.stderr)
        # Send mode alone is not proof of a live, correctly addressed peer.
        p = run('rc', *args, delivery='send')
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('cannot verify', p.stderr)
        p = run('tui', *args)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('live session peer', p.stderr)
        p = run('rc', 'subscribe', 'owner/repo', '--deliver-to', 'subagent',
                '--note', 'n', '--when', '{"path":"action","in":["opened"]}')
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)

    def test_codex_claim_refuses_before_writing_when_peer_cannot_start(self):
        env = dict(self.env, LOCAL_WEBHOOK_SESSION='test-codex',
                   CODEX_THREAD_ID='11111111-2222-3333-4444-555555555555',
                   LOCAL_WEBHOOK_CODEX_BIN='/nonexistent/codex')
        p = subprocess.run(['bash', str(REPO / 'modules/src/webhook-cli.sh'),
                            'subscribe', 'owner/repo', '--claim', '7',
                            '--events', 'actionable'], env=env,
                           capture_output=True, text=True, timeout=15)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('codex peer unavailable', p.stderr)
        self.assertFalse((self.state / 'filter.test-codex.json').exists())

    def _fake_codex_claim(self, *args, status='ok', **extra_env):
        """Run the claim wrapper against a fake webhook.py and a live fake peer.

        The fake logs every thread ensure_codex_peer is asked to serve in FAKE_LOG.
        """
        instances = self.state / 'instances'
        instances.mkdir(exist_ok=True)
        code = ("import os,socket,time; s=socket.socket(socket.AF_UNIX); "
                "d=os.open(os.environ['LOCAL_WEBHOOK_STATE_DIR']+'/instances',os.O_RDONLY); "
                "s.bind('/proc/self/fd/%d/test-codex.%d.sock' % (d,os.getpid())); "
                "s.listen(64); print('ready',flush=True); time.sleep(30)")
        peer = subprocess.Popen([sys.executable, '-c', code], env=self.env,
                                stdout=subprocess.PIPE, text=True)
        self.addCleanup(peer.stdout.close)
        def stop_peer():
            if peer.poll() is None:
                peer.terminate()
            peer.wait(timeout=5)
        self.addCleanup(stop_peer)
        self.assertEqual(peer.stdout.readline().strip(), 'ready')
        fake = self.root / 'fake-webhook.py'
        log = self.root / 'fake.log'
        log.unlink(missing_ok=True)
        fake.write_text("""import os, sys
FILTER_KEY = 'test-codex'
INSTANCE_DIR = os.path.join(os.environ['LOCAL_WEBHOOK_STATE_DIR'], 'instances')
def log(*a):
    open(os.environ['FAKE_LOG'], 'a').write(' '.join(a) + '\\n')
def read_codex_peer(key):
    # Before any ensure: the previous peer's record; afterwards the one ensure wrote.
    path = os.environ['FAKE_LOG']
    lines = [x.split() for x in open(path).read().splitlines() if x.startswith('ensure')] if os.path.exists(path) else []
    if lines:
        return {'thread': lines[-1][1]}
    return {'thread': os.environ['FAKE_PREVIOUS']} if os.environ.get('FAKE_PREVIOUS') else None
import re
GH_SHORTHAND = re.compile(r'^[A-Za-z0-9._-]+/(\\*|[A-Za-z0-9._-]+)$')
def topic_invalid_reason(pat): return '' if re.match(r'^[A-Za-z0-9._-]+:(?!\\*$)[!-~]+$', pat) else 'bad'
def ensure_codex_peer(thread):
    log('ensure', thread)
    return {'state': 'running', 'pid': int(os.environ['FAKE_PEER_PID'])}
def codex_peer_status(key=None):
    return {'alive': os.environ['FAKE_STATUS'] == 'ok', 'pid': int(os.environ['FAKE_PEER_PID']),
            'thread': os.environ['FAKE_PEER_THREAD']}
if __name__ == '__main__':
    log('delegate', *sys.argv[1:])
    print('subscribed')
    if os.environ['FAKE_STATUS'] == 'warn':
        print('local-webhook: WARNING - subscribed, but codex delivery is NOT wired: failed', file=sys.stderr)
""")
        env = dict(self.env, LOCAL_WEBHOOK_SESSION='test-codex',
                   AGENT_BOX_WEBHOOK_SCRIPT=str(fake), FAKE_PEER_PID=str(peer.pid),
                   FAKE_STATUS=status, FAKE_LOG=str(log),
                   FAKE_PEER_THREAD='11111111-2222-3333-4444-555555555555')
        for name in ('CODEX_THREAD_ID', 'CODEX_SESSION_ID', 'LOCAL_WEBHOOK_CODEX_THREAD',
                     'LOCAL_WEBHOOK_CLAUDE_DELIVERY'):
            env.pop(name, None)
        env.update(extra_env)
        p = subprocess.run(['bash', str(REPO / 'modules/src/webhook-cli.sh'), 'subscribe',
                            *args], env=env, capture_output=True, text=True, timeout=15)
        stop_peer()    # one live peer per call: a second would share the key
        return p, (log.read_text() if log.exists() else '')

    CLAIM = ('--claim', '7', '--events', 'actionable')

    def test_codex_claim_does_not_report_success_if_peer_fails_after_preflight(self):
        p, _ = self._fake_codex_claim('owner/repo', *self.CLAIM, status='warn',
                                      CODEX_THREAD_ID='11111111-2222-3333-4444-555555555555')
        self.assertNotEqual(p.returncode, 0)
        self.assertNotIn('subscribed', p.stdout)
        self.assertIn('claim was stored but its Codex peer failed', p.stderr)

    def test_codex_claim_checks_the_peer_again_after_the_write(self):
        # The delegate exits zero, but the peer is gone by the time it returns.
        p, _ = self._fake_codex_claim('owner/repo', *self.CLAIM, status='dead',
                                      CODEX_THREAD_ID='11111111-2222-3333-4444-555555555555')
        self.assertNotEqual(p.returncode, 0)
        self.assertNotIn('subscribed', p.stdout)
        self.assertIn('Codex peer is not reachable', p.stderr)
        p, _ = self._fake_codex_claim('owner/repo', *self.CLAIM,
                                      CODEX_THREAD_ID='11111111-2222-3333-4444-555555555555')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('subscribed', p.stdout)

    def test_codex_claim_does_not_touch_the_peer_for_a_malformed_topic(self):
        p, log = self._fake_codex_claim('github:', *self.CLAIM,
                                        CODEX_THREAD_ID='11111111-2222-3333-4444-555555555555')
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('invalid topic', p.stderr)
        self.assertNotIn('ensure', log)
        # A whole-source topic is refused by the delegate, so before the peer moves.
        p, log = self._fake_codex_claim('github:*', *self.CLAIM, '--codex-thread', 'task-b')
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(log, '')
        p, log = self._fake_codex_claim('github:owner/repo', *self.CLAIM, '--codex-thread', 'task-b',
                                        FAKE_PEER_THREAD='task-b')
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_codex_claim_restores_the_previous_peer_when_the_new_one_never_listens(self):
        # FAKE_PEER_PID names a process with no socket, so the readiness wait fails.
        p, log = self._fake_codex_claim('owner/repo', *self.CLAIM, '--codex-thread', 'task-b',
                                        FAKE_PREVIOUS='task-a', FAKE_PEER_PID='999999')
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('no live socket', p.stderr)
        self.assertEqual([x for x in log.splitlines() if x.startswith('ensure')],
                         ['ensure task-b', 'ensure task-a'])

    def test_codex_claim_checks_the_thread_the_delegate_will_use(self):
        # --codex-thread wins over the inherited thread; with no environment
        # thread at all it still selects the Codex path.
        p, log = self._fake_codex_claim(
            'owner/repo', *self.CLAIM, '--codex-thread', 'other-task',
            CODEX_THREAD_ID='11111111-2222-3333-4444-555555555555', FAKE_PEER_THREAD='other-task')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('ensure other-task', log)
        self.assertNotIn('ensure 1111', log)
        p, log = self._fake_codex_claim('owner/repo', *self.CLAIM, '--codex-thread', 'bare-task',
                                        FAKE_PEER_THREAD='bare-task')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('ensure bare-task', log)
        self.assertIn('delegate subscribe owner/repo --codex-thread bare-task', log)
        # The delegate refuses the one-word spelling, so refuse it before any peer moves.
        p, log = self._fake_codex_claim('owner/repo', *self.CLAIM, '--codex-thread=bare-task',
                                        CODEX_THREAD_ID='11111111-2222-3333-4444-555555555555')
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertEqual(log, '')
        # --no-codex-peer starts nothing, so the ordinary peer rule applies:
        # the fixture's live socket satisfies it, and no peer is started.
        p, log = self._fake_codex_claim('owner/repo', *self.CLAIM, '--no-codex-peer',
                                        CODEX_THREAD_ID='11111111-2222-3333-4444-555555555555')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn('ensure', log)
        p, log = self._fake_codex_claim('owner/repo', *self.CLAIM, '--no-codex-peer',
                                        CODEX_THREAD_ID='11111111-2222-3333-4444-555555555555',
                                        LOCAL_WEBHOOK_SESSION='nobody-here')
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('live session peer', p.stderr)

    def test_session_delivery_is_checked_in_every_spelling(self):
        for spelling in ('session', 'SESSION', ' Session '):
            p, log = self._fake_codex_claim('owner/repo', *self.CLAIM, '--deliver-to', spelling,
                                            LOCAL_WEBHOOK_SESSION='nobody-here')
            self.assertNotEqual(p.returncode, 0, spelling)
            self.assertIn('live session peer', p.stderr, spelling)
            self.assertEqual(log, '', spelling)

    def test_daemon_claim_resolves_peer_id_from_the_calling_child(self):
        # The SDK child gives Bash and its MCP peer different IDs. Run the
        # CLI and a socket-owning fake peer under the same real parent process.
        native = '6b4809ba-2da0-54d1-b97f-1788a4e8af6d'
        peer_id = '40e5c05c-344c-409d-8262-a1d77a6e4ac2'
        user = subprocess.run(['id', '-un'], capture_output=True, text=True, check=True).stdout.strip()
        owner = self.root / 'owner.py'
        owner.write_text("""import json, os, pathlib, socket, subprocess, sys, tempfile
state = pathlib.Path(os.environ['LOCAL_WEBHOOK_STATE_DIR'])
inst = state / 'instances'; inst.mkdir(exist_ok=True)
config = pathlib.Path(os.environ['HOME']) / '.claude' / 'sessions'; config.mkdir(parents=True)
with tempfile.TemporaryDirectory(prefix='wh-') as short:
    target = socket.socket(socket.AF_UNIX); target.bind(short + '/inbox'); target.listen(8)
    fields = open('/proc/%d/stat' % os.getpid()).read().rpartition(')')[2].split()
    (config / ('%d.json' % os.getpid())).write_text(json.dumps({'pid': os.getpid(),
        'sessionId': os.environ['CLAUDE_CODE_SESSION_ID'], 'procStart': fields[19],
        'entrypoint': 'sdk-cli', 'messagingSocketPath': short + '/inbox'}))
    code = "import os,socket,time; s=socket.socket(socket.AF_UNIX); d=os.open(os.environ['LOCAL_WEBHOOK_STATE_DIR']+'/instances',os.O_RDONLY); s.bind('/proc/self/fd/%d/%s.c40e5c05c.%d.sock' % (d,os.environ['LOCAL_WEBHOOK_SESSION'],os.getpid())); s.listen(10); print('ready',flush=True); time.sleep(30)"
    peer = subprocess.Popen([sys.executable, '-c', code],
        env=dict(os.environ, CLAUDE_CODE_SESSION_ID=sys.argv[2]), stdout=subprocess.PIPE, text=True)
    try:
        assert peer.stdout.readline().strip() == 'ready'
        cmd = ['bash', sys.argv[1], 'subscribe', 'owner/repo', '--claim', '7', '--events', 'actionable']
        good = subprocess.run(cmd, env=os.environ, capture_output=True, text=True)
        peer.terminate(); peer.wait()
        bad = subprocess.run(cmd, env=os.environ, capture_output=True, text=True)
        peer.stdout.close()
        peer = subprocess.Popen([sys.executable, '-c', code],
            env=dict(os.environ, CLAUDE_CODE_SESSION_ID=sys.argv[2],
                     LOCAL_WEBHOOK_CLAUDE_TARGET=short + '/wrong'), stdout=subprocess.PIPE, text=True)
        assert peer.stdout.readline().strip() == 'ready'
        wrong = subprocess.run(cmd, env=os.environ, capture_output=True, text=True)
        # A bound but closed inbox has no listener: the claim must be refused.
        peer.terminate(); peer.wait(); peer.stdout.close()
        peer = subprocess.Popen([sys.executable, '-c', code],
            env=dict(os.environ, CLAUDE_CODE_SESSION_ID=sys.argv[2]), stdout=subprocess.PIPE, text=True)
        assert peer.stdout.readline().strip() == 'ready'
        target.close()
        dead = subprocess.run(cmd, env=os.environ, capture_output=True, text=True)
        print(json.dumps({'good': good.returncode, 'bad': bad.returncode, 'dead': dead.returncode,
                          'wrong': wrong.returncode, 'error': bad.stderr}))
    finally:
        if peer.poll() is None: peer.terminate(); peer.wait()
        peer.stdout.close(); target.close()
""")
        env = dict(self.env, LOCAL_WEBHOOK_SESSION=user + '-rc',
                   LOCAL_WEBHOOK_CLAUDE_DELIVERY='send', CLAUDE_CODE_SESSION_ID=native)
        env.pop('CODEX_THREAD_ID', None)
        # Records live under the fixture's home whatever the developer exports.
        env['CLAUDE_CONFIG_DIR'] = str(self.root / '.claude')
        result = subprocess.run([sys.executable, str(owner),
                                 str(REPO / 'modules/src/webhook-cli.sh'), peer_id],
                                env=env, capture_output=True, text=True, timeout=30, check=True)
        values = json.loads(result.stdout)
        self.assertEqual(values['good'], 0, values)
        self.assertNotEqual(values['bad'], 0, values)
        self.assertNotEqual(values['wrong'], 0, values)
        self.assertNotEqual(values['dead'], 0, values)
        self.assertIn('cannot verify', values['error'])
        self.assertTrue((self.state / ('filter.%s-rc.c40e5c05c.json' % user)).is_file())
        self.assertFalse((self.state / ('filter.%s-rc.c6b4809ba.json' % user)).exists())


if __name__ == '__main__':
    unittest.main()
