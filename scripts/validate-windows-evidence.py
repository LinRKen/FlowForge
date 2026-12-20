import json
from pathlib import Path
import re
import subprocess
import sys


def validate(path: Path, version: str, candidate: str) -> None:
    if '-' in version:
        raise ValueError('The formal gate requires the final Stable VERSION, not an RC.')
    report = json.loads(path.read_text(encoding='utf-8-sig'))
    if report['platform'] != 'windows' or report['commits']['stable'] != candidate:
        raise ValueError('Expected Windows evidence for this exact Stable candidate.')
    beta = report['commits']['beta']
    if not re.fullmatch(r'[0-9a-f]{40}', beta) or beta == candidate:
        raise ValueError('Expected a separate, exact Beta commit.')
    subprocess.run(['git', 'merge-base', '--is-ancestor', beta, 'refs/heads/develop'], check=True)
    beta_version = subprocess.check_output(['git', 'show', f'{beta}:VERSION'], text=True).strip()
    channels = report['channels']
    for name, port, expected in [('stable', 8765, version), ('beta', 8766, beta_version)]:
        entry = channels[name]
        if entry['port'] != port or entry['version'] != expected or entry['stopped'] is not True:
            raise ValueError(f'Incomplete or wrong version/port in the {name} smoke evidence.')
        boots = [entry[key] for key in ('initial_boot', 'restart_boot', 'start_boot', 'peer_boot_unchanged')]
        if not all(isinstance(val, str) and val for val in boots) or len(set(boots)) != len(boots):
            raise ValueError(f'Missing or unchanged boot IDs for {name}.')
    for field in ('data', 'repository'):
        stable, beta = (channels[name][field] for name in ('stable', 'beta'))
        if not stable or not beta or stable == beta:
            raise ValueError(f'Stable and Beta must have separate {field} paths.')


if __name__ == '__main__':
    try:
        validate(Path(sys.argv[1]), sys.argv[2], sys.argv[3])
    except (IndexError, KeyError, OSError, TypeError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(f'Windows release gate: {exc}')
    print('Windows smoke report matches this candidate and the tested Beta commit.')
