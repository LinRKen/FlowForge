import asyncio
import os
from pathlib import Path
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from flowforge.build.sandbox import is_bwrap_available
from flowforge.web.server import create_app
from tests.test_general_chats import _setup_workspace_fixture


class BuildThreadIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_project_and_task_threads_survive_verified_merge(self):
        if not is_bwrap_available():
            self.skipTest('Build chat requires bubblewrap')
        temp = tempfile.TemporaryDirectory(dir=Path.home())
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        cfg = _setup_workspace_fixture(root)['cfg']
        repo = root / 'beta'
        repo.mkdir()
        origin = root / 'origin.git'

        def git(path, *args):
            return subprocess.check_output(['git', '-C', str(path), *args], text=True,
                                           stderr=subprocess.PIPE).strip()

        git(root, 'init', '--bare', str(origin))
        git(repo, 'init', '-b', 'develop')
        git(repo, 'config', 'user.name', 'Build Test')
        git(repo, 'config', 'user.email', 'build@example.test')
        (repo / 'readme').touch()
        git(repo, 'add', 'readme')
        git(repo, 'commit', '-m', 'initial')
        base = git(repo, 'rev-parse', 'HEAD')
        git(repo, 'branch', 'main')
        git(repo, 'remote', 'add', 'origin', str(origin))
        git(repo, 'push', 'origin', 'develop')

        with patch.dict(os.environ, {'CODEX_HOME': str(root / 'codex')}):
            app = create_app(cfg)
        async with TestClient(TestServer(app)) as client:
            async def req(method, path, status=200, **kwargs):
                async with client.request(method, path, **kwargs) as response:
                    body = await response.json()
                    self.assertEqual(response.status, status, body)
                    return body

            check = 'test -f feature.txt && git rev-parse --verify HEAD^2'
            created = await req('POST', '/api/build/projects/bootstrap', 201, json={
                'name': 'FlowForge EA', 'local_repo': str(repo), 'git_workflow': 'git-flow', 'verify_commands': [check],
            })
            main = created['thread']
            url = '/api/build/projects/' + created['project']['project_id']
            self.assertEqual(main['cwd'], str(repo))
            self.assertEqual(main['thread_type'], 'build_main')
            self.assertEqual((await req('POST', url + '/thread'))['thread']['name'], main['name'])
            self.assertEqual((await req('GET', f"/api/conversations/{main['name']}/turns"))['items'], [])
            await req('POST', '/api/chats', json={'title': 'Existing chat'})
            created_task = await req('POST', url + '/worktrees', 201, json={'task': 'add feature'})
            wt, task = created_task['worktree'], created_task['thread']
            task_url = f"{url}/worktrees/{wt['id']}"
            self.assertEqual(wt['base_sha'], base)
            self.assertTrue(wt['branch'].startswith('feature/'))
            self.assertEqual(wt['parent_conv_id'], main['name'])
            self.assertEqual(task['cwd'], wt['path'])
            self.assertEqual((await req('POST', task_url + '/thread'))['thread']['name'], task['name'])
            threads = (await req('GET', '/api/threads'))['threads']
            self.assertIn('DemoRa', {t['name'] for t in threads})
            self.assertIn('Existing chat', {t['title'] for t in threads})
            self.assertEqual({t['thread_type'] for t in threads if t.get('build')}, {'build_main', 'build_task'})

            def fake_turn(_harness, prompt, **kw):
                result = subprocess.run(kw['command_wrapper'](['/bin/sh', '-c', 'touch feature.txt && test -e readme']),
                                        capture_output=True, timeout=5)
                if not kw['no_server'] or (result.returncode == 0) != (prompt == 'Edit feature'):
                    raise AssertionError(result.stderr)
                return SimpleNamespace(outcome='completed', conversation_id='native-' + kw['conversation_id'],
                                       response_text='Done', completed_at='2026-12-21T00:00:00Z',
                                       duration_seconds=0.1, error=None, returncode=0, usage=None,
                                       permission_denied_detected=False, tool_errors=[])

            async def run_turn(entry, prompt):
                conv = '/api/conversations/' + entry['conversation_id']
                await req('POST', conv + '/chat', json={'prompt': prompt})
                async with asyncio.timeout(5):
                    while True:
                        history = await req('GET', conv + '/turns')
                        if not history['runtime']['active'] and history['items']:
                            self.assertEqual(history['items'][0]['outputs'][0]['text'], 'ok', history)
                            return
                        await asyncio.sleep(0.02)

            with patch('flowforge.web.manager.run_harness_turn', side_effect=fake_turn):
                await run_turn(main, 'Inspect source')
                await run_turn(task, 'Edit feature')
            self.assertFalse((repo / 'feature.txt').exists())
            self.assertTrue((Path(wt['path']) / 'feature.txt').exists())
            self.assertEqual((await req('POST', task_url + '/merge', 409, json={}))['blocked_by'],
                             'approved_checks_required')
            self.assertEqual(git(repo, 'rev-parse', 'HEAD'), base)

            conv = f"/api/conversations/native-{task['name']}"
            checking, release = threading.Event(), threading.Event()
            from flowforge.build import worktree
            original_gate = worktree.run_verification_gate

            def controlled_gate(*args, **kwargs):
                checking.set()
                if not release.wait(timeout=8):
                    raise TimeoutError('test did not release verification')
                return original_gate(*args, **kwargs)

            with patch.object(worktree, 'run_verification_gate', side_effect=controlled_gate):
                pending = asyncio.create_task(req('POST', task_url + '/merge', json={'selected_checks': [check]}))
                try:
                    self.assertTrue(await asyncio.to_thread(checking.wait, 5))
                    for endpoint in ('/chat', '/queue'):
                        blocked = await req('POST', conv + endpoint, 409, json={'prompt': 'Try during merge'})
                        self.assertIn('验收', blocked['error'])
                finally:
                    release.set()
                    merged = await pending

            self.assertTrue(merged['push']['ok'])
            sha = merged['merged_sha']
            self.assertEqual(git(origin, 'rev-parse', 'develop'), sha)
            parents = git(repo, 'rev-list', '--parents', '-n', '1', sha).split()
            self.assertEqual(parents[:2], [sha, base])
            self.assertEqual(len(parents), 3)
            self.assertEqual(git(repo, 'rev-parse', 'main'), base)
            self.assertFalse(Path(wt['path']).exists())
            hist = await req('GET', conv + '/turns')
            self.assertEqual(hist['items'][0]['outputs'][0]['text'], 'ok')
            hist = await req('GET', f"/api/conversations/native-{main['name']}/turns")
            self.assertTrue(any(sha[:12] in row['outputs'][0]['text'] for row in hist['items']))
            blocked = await req('POST', conv + '/chat', 409, json={'prompt': 'Try after merge', 'cwd': str(repo)})
            self.assertIn('已结束', blocked['error'])
