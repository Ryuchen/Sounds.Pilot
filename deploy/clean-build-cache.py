"""Reclaim old Pilot build caches without stopping services. Preview unless --apply."""
import argparse
import inspect
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time

ROOT = Path.cwd().resolve()
CONTEXT = 'colima-pilot-local'
PROJECT = 'pilot-docker-local'
MODULES = {'node_modules': '', 'admin_modules': 'admin', 'boss_modules': 'boss',
           'provider_modules': 'provider', 'shared_modules': 'shared'}
AGE_HOURS = 168


def run(*args, **kwargs):
    return subprocess.run(args, text=True, capture_output=True, check=True, **kwargs).stdout.strip()


def docker(*args, **kwargs):
    return run('docker', '--context', CONTEXT, *args, **kwargs)


def clean_vite(modules, apply):
    cutoff = time.time() - AGE_HOURS * 3600
    if modules.is_symlink() or modules.resolve() != modules:
        raise ValueError(f'Unexpected module path: {modules}')
    for dirname in ('.vite', '.vite-temp'):
        cache = modules / dirname
        if not cache.is_dir() or cache.is_symlink():
            continue
        entries = [cache, *cache.rglob('*')]
        if any(p.is_symlink() or p.is_mount() or p.stat().st_mtime >= cutoff for p in entries):
            continue
        size = sum(p.stat().st_size for p in entries if p.is_file())
        if apply:
            shutil.rmtree(cache)
        print('Removed' if apply else 'Eligible', cache, size, 'bytes')


def local_caches(apply):
    processes = run('ps', '-Ax', '-o', 'command=').splitlines()
    if any('/vite/bin/' in p or '/.bin/vite' in p or p.startswith('vite ') for p in processes):
        print('Host Vite is active. Skipping host caches.')
        return
    for app in MODULES.values():
        clean_vite(ROOT / 'fronted' / app / 'node_modules', apply)


def volume_caches(apply):
    # Compose mounts the same dependency volumes in multiple services.
    available = docker('volume', 'ls', '-q', '--filter', f'label=com.docker.compose.project={PROJECT}').splitlines()
    for key in MODULES:
        name = f'{PROJECT}_{key}'
        if name not in available:
            continue
        volume = json.loads(docker('volume', 'inspect', name))[0]
        if (volume['Driver'] != 'local' or volume.get('Options') or
                volume['Labels'].get('com.docker.compose.project') != PROJECT or
                volume['Labels'].get('com.docker.compose.volume') != key):
            raise ValueError(f'Unexpected volume: {name}')
        if docker('ps', '-q', '--filter', f'volume={name}'):
            print('In use, skipping', name)
            continue
        print('Checking', name)
        code = ('from pathlib import Path\nimport shutil, time\n'
                f'AGE_HOURS = {AGE_HOURS}\n' + inspect.getsource(clean_vite)
                + f"\nclean_vite(Path('/modules'), {apply})\n")
        out = docker('run', '--rm', '--pull=never', '--network=none', '--read-only',
                     '--cap-drop=ALL', '--security-opt=no-new-privileges', '-i',
                     '--mount', f'type=volume,source={name},target=/modules,volume-nocopy',
                     '--entrypoint', 'python', 'python:3.13-slim', '-I', '-', input=code)
        if out:
            print(out)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    if (run('git', 'rev-parse', '--show-toplevel') != str(ROOT) or
            not (ROOT / 'deploy/docker-local/compose.yml').is_file() or
            run('git', 'remote', 'get-url', 'origin') not in
            {'https://github.com/Ryuchen/Sounds.Pilot.git', 'git@github.com:Ryuchen/Sounds.Pilot.git'}):
        raise ValueError('Run from the Pilot checkout')
    local_caches(args.apply)
    if not shutil.which('docker') or CONTEXT not in run('docker', 'context', 'ls', '--format', '{{.Name}}').splitlines():
        print('Pilot Docker context absent. Skipping Docker.')
        return
    endpoint = docker('context', 'inspect', CONTEXT, '--format', '{{.Endpoints.docker.Host}}')
    socket = Path.home() / '.colima/pilot-local/docker.sock'
    if endpoint != 'unix://' + str(socket):
        raise ValueError('Unexpected Docker endpoint')
    if not socket.is_socket():
        print('Pilot VM stopped. Skipping Docker.')
        return
    if docker('info', '--format', '{{.Name}}') != CONTEXT:
        raise ValueError('Unexpected Docker engine')
    owners = docker('ps', '-a', '--filter', f'label=com.docker.compose.project={PROJECT}',
                    '--format', '{{.Label "com.docker.compose.project.working_dir"}}')
    if set(owners.splitlines()) - {''} != {str(ROOT / 'deploy/docker-local')}:
        raise ValueError('Cannot confirm Pilot compose owner')
    volume_caches(args.apply)
    builder = docker('buildx', 'inspect', CONTEXT)
    fields = {line.split(':', 1)[0]: line.split(':', 1)[1].strip()
              for line in builder.splitlines() if ':' in line}
    if fields.get('Endpoint') != CONTEXT or fields.get('Driver') != 'docker':
        raise ValueError('Unexpected buildx builder')
    print(docker('system', 'df', '--format', '{{.Type}} {{.Size}} {{.Reclaimable}}'))
    if args.apply:
        result = docker('buildx', 'prune', '--builder', CONTEXT, '--force',
                        '--filter', f'until={AGE_HOURS}h', '--reserved-space', '4GB')
        print(result.splitlines()[-1] if result else 'No build cache reclaimed')
    else:
        print(f'Preview only. BuildKit will prune unused cache older than {AGE_HOURS}h, keeping 4GB.')


if __name__ == '__main__':
    try:
        main()
    except subprocess.CalledProcessError as error:
        sys.exit(error.stderr.strip() or str(error))
