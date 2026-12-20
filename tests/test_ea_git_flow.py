from pathlib import Path
import subprocess
import tempfile
import unittest

from flowforge.build.git_graph import execute_git_action
from flowforge.build.vault import BuildProjectConfig
from flowforge.build.worktree import WorktreeManager


class GitFlowIntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / 'develop'
        self.remote = self.root / 'origin.git'
        self.repo.mkdir()
        self.remote.mkdir()
        self.git(self.remote, 'init', '--bare')
        self.git(self.repo, 'init', '-b', 'main')
        self.git(self.repo, 'config', 'user.name', 'Test')
        self.git(self.repo, 'config', 'user.email', 'test@example.test')
        (self.repo / 'initial').touch()
        self.git(self.repo, 'add', 'initial')
        self.git(self.repo, 'commit', '-m', 'initial')
        self.git(self.repo, 'switch', '-c', 'develop')
        self.git(self.repo, 'remote', 'add', 'origin', str(self.remote))
        self.git(self.repo, 'push', 'origin', 'develop')
        hooks = Path(__file__).resolve().parents[1] / 'scripts' / 'git-hooks'
        self.git(self.repo, 'config', 'core.hooksPath', str(hooks))
        self.check = 'test -f feature.txt && test -f integration.txt && git rev-parse --verify HEAD^2'
        self.project = BuildProjectConfig(
            project_id='ea', name='EA', local_repo=str(self.repo), vault_dir=str(self.root / 'vault'),
            git_workflow='git-flow', verify_commands=[self.check, 'false'],
        )
        self.mgr = WorktreeManager(worktrees_root=self.root / 'worktrees', codex_home=self.root / 'codex')

    def git(self, repo, *args, check=True):
        return subprocess.run(['git', '-C', str(repo), *args], check=check, capture_output=True, text=True)

    def sha(self, repo, ref='HEAD'):
        return self.git(repo, 'rev-parse', ref).stdout.strip()

    def feature(self):
        wt = self.mgr.create_worktree(self.project, task_slug='detect-feature')
        path = Path(wt['path'])
        (path / 'feature.txt').touch()
        self.git(path, 'add', 'feature.txt')
        self.git(path, 'commit', '-m', 'feature')
        return wt, path

    def test_checks_run_on_actual_merge_and_only_verified_merge_is_pushed(self):
        main = self.sha(self.repo, 'main')
        wt, path = self.feature()
        self.assertEqual(wt['base_sha'], main)
        (self.repo / 'integration.txt').touch()
        self.git(self.repo, 'add', 'integration.txt')
        self.git(self.repo, 'commit', '-m', 'integration change after feature creation')
        before = self.sha(self.repo)
        develop_push = self.git(self.repo, 'push', 'origin', 'develop', check=False)
        self.assertNotEqual(develop_push.returncode, 0)
        self.assertIn('verified Build merge', develop_push.stderr)
        self.assertNotEqual(self.git(self.repo, 'push', 'origin', 'main', check=False).returncode, 0)
        self.assertNotEqual(self.git(self.repo, 'push', 'origin', 'HEAD:refs/heads/release/0.1.0', check=False).returncode, 0)
        self.git(self.repo, 'tag', 'v0.1.0')
        self.assertNotEqual(self.git(self.repo, 'push', 'origin', 'refs/tags/v0.1.0', check=False).returncode, 0)
        graph = execute_git_action(self.repo, action='push', branch='develop', push_policy='main_auto', git_workflow='git-flow')
        self.assertFalse(graph['ok'])
        graph = execute_git_action(path, action='push', git_workflow='git-flow')
        self.assertTrue(graph['ok'])
        self.assertEqual(self.sha(self.remote, wt['branch']), self.sha(path))
        for checks, blocked in [(None, 'approved_checks_required'), (['true'], 'approved_checks_required'), (['false'], 'verification_gate')]:
            result = self.mgr.merge_worktree(self.project, wt['id'], selected_checks=checks)
            self.assertEqual(result['blocked_by'], blocked)
            self.assertEqual(self.sha(self.repo), before)
            self.assertEqual(self.sha(self.remote, 'develop'), main)
        feature = self.sha(path)
        result = self.mgr.merge_worktree(self.project, wt['id'], selected_checks=[self.check])
        self.assertTrue(result['push']['ok'], result['push'])
        merged = result['merged_sha']
        self.assertEqual(self.sha(self.remote, 'develop'), merged)
        self.assertEqual(self.sha(self.repo, merged + '^1'), before)
        self.assertEqual(self.sha(self.repo, merged + '^2'), feature)
        self.assertEqual(self.sha(self.repo, 'main'), main)

    def test_retry_push_reuses_the_verified_merge(self):
        wt, _ = self.feature()
        (self.repo / 'integration.txt').touch()
        self.git(self.repo, 'add', 'integration.txt')
        self.git(self.repo, 'commit', '-m', 'integration file')
        self.git(self.repo, 'remote', 'set-url', 'origin', str(self.root / 'missing.git'))
        first = self.mgr.merge_worktree(self.project, wt['id'], selected_checks=[self.check])
        self.assertTrue(first['ok'])
        self.assertFalse(first['push']['ok'])
        self.git(self.repo, 'remote', 'set-url', 'origin', str(self.remote))
        retry = self.mgr.merge_worktree(self.project, wt['id'])
        self.assertTrue(retry['push']['ok'], retry['push'])
        self.assertEqual(self.sha(self.remote, 'develop'), first['merged_sha'])
