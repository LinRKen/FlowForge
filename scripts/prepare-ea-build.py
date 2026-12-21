#!/usr/bin/env python3
"""Seed the FlowForge EA project in Stable; the server opens its thread at startup."""

import argparse
from pathlib import Path
import subprocess

from flowforge.build.vault import bootstrap_project_zero_token, list_build_projects, load_build_project
from flowforge.config import load_config
from flowforge.web.build_threads import build_vault_root_for_config


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--stable-config', type=Path, required=True)
    parser.add_argument('--beta-config', type=Path, required=True)
    args = parser.parse_args()
    if not args.beta_config.is_file() or not args.stable_config.is_file():
        parser.error('Provide the actual config.yaml files for both channels.')
    stable = build_vault_root_for_config(load_config(args.stable_config))
    beta = build_vault_root_for_config(load_config(args.beta_config))
    if stable.is_relative_to(beta.parent) or beta.is_relative_to(stable.parent):
        parser.error('Stable and Beta must use separate runtime directories.')
    project_id = 'flowforge__FlowForge-EA'
    try:
        source = load_build_project(beta / 'projects' / 'flowforge' / 'FlowForge-EA')
        repo = Path(source.local_repo).resolve(strict=True)
        branch = subprocess.check_output(['git', '-C', str(repo), 'branch', '--show-current'], text=True).strip()
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f'Cannot read the Beta Build project: {exc}\n')
    if source.project_id != project_id or source.git_workflow != 'git-flow' or branch != 'develop' or not source.verify_commands:
        parser.error('Beta must have a FlowForge EA Git Flow project on develop with approved checks.')
    existing = next((p for p in list_build_projects(stable) if p.project_id == project_id), None)
    if existing:
        if Path(existing.local_repo).resolve() != repo or existing.git_workflow != 'git-flow':
            parser.error('The Stable project already exists with a different configuration. Resolve it before seeding.')
        print(f'Existing Stable Build project preserved: {existing.vault_dir}')
        return
    if (stable / 'projects' / 'flowforge' / 'FlowForge-EA' / 'project.json').exists():
        parser.error('The existing Stable project.json could not be read. Repair it before seeding.')
    result = bootstrap_project_zero_token(
        vault_root=stable, name='FlowForge EA', group='flowforge', local_repo=repo,
        git_workflow='git-flow', push_policy='feature_auto', sandbox_tier='workspace',
        verify_commands=source.verify_commands,
    )
    print(f"Stable Build project prepared: {result['project']['vault_dir']}")


if __name__ == '__main__':
    main()
