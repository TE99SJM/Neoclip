"""Deploy NeoClip V2.2.1 to the TEST server only (port 8001), or roll it back.

Production (container neoclip-web, port 8000) is never built, stopped,
restarted or reconfigured. The script records production's container Id and
StartedAt before and after, and fails loudly if either changed.

Usage (run on mserver as the user that owns ~/neoclip-test-server):
  python3 deploy_v221_test.py inspect            # read-only checks, changes nothing
  python3 deploy_v221_test.py deploy  --ref <V2.2.1 commit SHA>
  python3 deploy_v221_test.py rollback           # back to V2.2 (45e6be2) + previous compose.json
"""
import argparse
import json
import shutil
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

SOURCE = 'NeoClip-code-before-cleanup-20261028-164840/NeoClip-Web/neoclip-web'
V22_REF = '45e6be25eb1b2a0a536aeee158f7d99f29c7421d'
V221_IMAGE = 'neoclip:v2.2.1'
ROLLBACK_IMAGE = 'neoclip:v2.2-test-rollback'
PROD_CONTAINER, PROD_PORT = 'neoclip-web', 8000
TEST_CONTAINER, TEST_PORT, TEST_SERVICE = 'neoclip-test-server', 8001, 'neoclip-test'
TEST_DIR = Path.home() / 'neoclip-test-server'
REPO = TEST_DIR / 'repo'
COMPOSE = TEST_DIR / 'compose.json'
BACKUP = TEST_DIR / 'compose.json.before-v2.2.1'
STATE = TEST_DIR / 'v2.2.1-deploy-state.json'
IDLE = ('idle', 'done', 'cancelled', 'error')


def run(args, cwd=None, capture=False):
    return subprocess.run(args, cwd=cwd, check=True, text=True,
                          stdout=subprocess.PIPE if capture else None).stdout


def api(port, endpoint):
    with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/{endpoint}', timeout=10) as response:
        return json.load(response)


def production_identity():
    out = run(['docker', 'inspect', '-f', '{{.Id}} {{.State.StartedAt}} {{.Image}}', PROD_CONTAINER], capture=True)
    container_id, started, image = out.split()
    return {'id': container_id, 'started': started, 'image': image}


def compose(*args, file=COMPOSE):
    return ['docker', 'compose', '--project-directory', str(TEST_DIR), '-f', str(file), *args]


def require_test_idle():
    status = api(TEST_PORT, 'render/status')
    if status.get('status') not in IDLE or status.get('active'):
        raise SystemExit('The test server is rendering. Let it finish, then run this again.')


def inspect():
    prod = production_identity()
    print('Production container:', prod['id'][:12], 'started', prod['started'])
    print('Production build    :', api(PROD_PORT, 'status').get('build'))
    test_image = run(['docker', 'inspect', '-f', '{{.Image}}', TEST_CONTAINER], capture=True).strip()
    print('Test container image:', test_image[:19])
    print('Test build          :', api(TEST_PORT, 'status').get('build'))
    print('Test checkout       :', run(['git', 'rev-parse', 'HEAD'], cwd=REPO, capture=True).strip())
    config = json.loads(run(compose('config', '--format', 'json'), cwd=TEST_DIR, capture=True))
    service = config['services'][TEST_SERVICE]
    mounts = {v.get('target'): v.get('source') for v in service.get('volumes', [])}
    print('Test /app/app mount :', mounts.get('/app/app'))
    print('Test queue file     :', service.get('environment', {}).get('NEOCLIP_QUEUE_FILE'))
    if run(['git', 'status', '--porcelain'], cwd=REPO, capture=True).strip():
        print('WARNING: test checkout has local edits; deploy will refuse to switch.')
    print('Test render status  :', api(TEST_PORT, 'render/status').get('status'))
    return prod, config


def wait_for_build(port, expected, timeout=120):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            build = api(port, 'status').get('build')
            if build == expected:
                return build
        except OSError:
            pass
        time.sleep(2)
    raise SystemExit(f'Port {port} did not report build {expected} within {timeout}s')


def verify_production(before):
    after = production_identity()
    if after != before:
        raise SystemExit(f'PRODUCTION CHANGED: before={before} after={after}')
    print('Production untouched: same container', after['id'][:12], 'started', after['started'])


def smoke_test():
    status = api(TEST_PORT, 'status')
    state = api(TEST_PORT, 'state')
    queue = api(TEST_PORT, 'proxy/queue')
    events = api(TEST_PORT, 'diagnostics/events?limit=5')
    resources = api(TEST_PORT, 'diagnostics/resources')
    with urllib.request.urlopen(f'http://127.0.0.1:{TEST_PORT}/', timeout=10) as response:
        page = response.read().decode('utf-8', 'replace')
    assert status['build'] == '2.2.1', status.get('build')
    assert 'V2.2.1' in page and 'audioOnlyButton' in page, 'GUI is not V2.2.1'
    assert 'pause_mode' in queue and 'events' in events and 'mem_total_mb' in resources
    print('Smoke test passed: build', status['build'], '-', state.get('total_queued_clips'), 'queued clips,',
          'proxy pause mode', queue['pause_mode'])


def deploy(ref):
    before, config = inspect()
    run(['git', 'fetch', 'origin', 'release/v2.2.1'], cwd=REPO)
    run(['git', 'cat-file', '-e', f'{ref}:{SOURCE}/app/diagnostics.py'], cwd=REPO)
    if run(['git', 'status', '--porcelain'], cwd=REPO, capture=True).strip():
        raise SystemExit('Test checkout has local edits; review them before deploying.')
    require_test_idle()

    previous_ref = run(['git', 'rev-parse', 'HEAD'], cwd=REPO, capture=True).strip()
    previous_image = run(['docker', 'inspect', '-f', '{{.Image}}', TEST_CONTAINER], capture=True).strip()
    run(['docker', 'tag', previous_image, ROLLBACK_IMAGE])
    if not BACKUP.exists():
        shutil.copy2(COMPOSE, BACKUP)
    STATE.write_text(json.dumps({'previous_ref': previous_ref, 'previous_image': previous_image,
                                 'production': before}, indent=2) + '\n')

    print('Building', V221_IMAGE, 'from', ref[:12], '(production image is not touched)...', flush=True)
    with tempfile.TemporaryDirectory(prefix='neoclip-v221-') as scratch:
        archive = subprocess.Popen(['git', 'archive', f'{ref}:{SOURCE}'], cwd=REPO, stdout=subprocess.PIPE)
        subprocess.run(['tar', '-x', '-C', scratch], stdin=archive.stdout, check=True)
        if archive.wait():
            raise SystemExit('git archive failed')
        run(['docker', 'build', '-t', V221_IMAGE, '--label', f'neoclip.commit={ref}', scratch])
    image_id = run(['docker', 'image', 'inspect', '-f', '{{.Id}}', V221_IMAGE], capture=True).strip()
    verify_production(before)

    service = config['services'][TEST_SERVICE]
    service['image'] = V221_IMAGE
    service.pop('build', None)
    prepared = TEST_DIR / 'compose.json.v2.2.1'
    prepared.write_text(json.dumps(config, indent=2) + '\n')
    run(compose('config', '--quiet', file=prepared), cwd=TEST_DIR)

    require_test_idle()
    run(['git', 'switch', '--detach', ref], cwd=REPO)
    shutil.copy2(prepared, COMPOSE)
    run(compose('up', '-d', '--no-deps', '--force-recreate', '--wait', '--wait-timeout', '120', TEST_SERVICE),
        cwd=TEST_DIR)
    wait_for_build(TEST_PORT, '2.2.1')
    smoke_test()
    verify_production(before)
    print('V2.2.1 image ID:', image_id)
    print(f'Test server: http://<mserver>:{TEST_PORT}/  (reload the page once)')
    print('Rollback: python3 deploy_v221_test.py rollback')


def rollback():
    before = production_identity()
    saved = json.loads(STATE.read_text()) if STATE.exists() else {}
    ref = saved.get('previous_ref', V22_REF)
    require_test_idle()
    if BACKUP.exists():
        shutil.copy2(BACKUP, COMPOSE)
    run(['git', 'switch', '--detach', ref], cwd=REPO)
    run(compose('up', '-d', '--no-deps', '--force-recreate', '--wait', '--wait-timeout', '120', TEST_SERVICE),
        cwd=TEST_DIR)
    print('Test server back on', ref[:12], '- build', api(TEST_PORT, 'status').get('build'))
    verify_production(before)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('action', choices=('inspect', 'deploy', 'rollback'))
    parser.add_argument('--ref', help='V2.2.1 commit SHA (deploy only)')
    args = parser.parse_args()
    if args.action == 'inspect':
        inspect()
    elif args.action == 'deploy':
        if not args.ref:
            parser.error('deploy needs --ref <commit SHA>')
        deploy(args.ref)
    else:
        rollback()


if __name__ == '__main__':
    main()
