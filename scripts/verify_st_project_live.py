"""Fresh folder import through the deployed HTTP entry point, with real inference.

Explicit opt-in CLI; keeps credentials in memory and never resumes checkpoints.
"""

import argparse
import io
import json
import sys
import time
import uuid
import zipfile
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packages.adapters.st_code import tokens


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('folder', type=Path)
    parser.add_argument('--base', default='http://127.0.0.1:18765')
    parser.add_argument('--credentials', type=Path, default=Path('deploy/runtime/initial-admin.credentials'))
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--title', default='文件夹默认操作完整验收')
    parser.add_argument('--order-from', type=Path, help='Preserve the file order of a saved request')
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with httpx.Client(base_url=args.base+'/api/v1', trust_env=False, timeout=30) as client:
        for _ in range(60):
            try:
                if client.get('/auth/me').status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(1)
        else:
            raise RuntimeError('Application entry point not ready')
        def write(path, **kwargs):
            csrf = client.get('/auth/me').raise_for_status().json()['csrf_token']
            return client.post(path, headers={'Origin':args.base, 'X-CSRF-Token':csrf,
                                              'Idempotency-Key':str(uuid.uuid4())}, **kwargs).raise_for_status().json()
        credentials = json.loads(args.credentials.read_text())
        write('/auth/login', json={k:credentials[k] for k in ('username','password')})
        try:
            for _ in range(60):
                health = client.get('/health').raise_for_status().json()
                if any(c['name']=='opencode/model' and c['ready'] for c in health['components']):
                    break
                time.sleep(1)
            else:
                raise RuntimeError('Model not ready')
            files = [('files', (args.folder.name+'/'+p.relative_to(args.folder).as_posix(), p.read_bytes(), 'text/plain'))
                     for p in args.folder.rglob('*') if p.is_file() and p.suffix.lower() in {'.st','.scl'}]
            if args.order_from:
                paths = [f['path'] for f in json.loads(args.order_from.read_text())['files']]
                assert set(paths) == {f[1][0] for f in files}
                files.sort(key=lambda f: paths.index(f[1][0]))
            imported = write('/st-project/import', files=files)
            request = dict(schema_version='1.0', title=args.title, filename='project.st',
                           files=imported['files'], dialect='generic', instructions='',
                           actions=['comment','test','review','fix'])
            (args.output/'request.json').write_text(json.dumps(request, ensure_ascii=False, indent=2))
            run = write('/st-runs', json=request)
            print('Fresh run:', run['run_id'], flush=True)
            (args.output/'run-id.txt').write_text(run['run_id'])
            start, previous = time.monotonic(), None
            while run['status'] in {'queued','running'}:
                time.sleep(3)
                run = client.get('/st-runs/'+run['run_id']).raise_for_status().json()
                project = run.get('project') or {}
                progress = (run['status'], run['stage'], project.get('completed_units'), project.get('current_path'), run['attempt_count'])
                if progress != previous:
                    print(round(time.monotonic()-start), progress, flush=True)
                    previous = progress
                if time.monotonic()-start > 3600:
                    write('/st-runs/'+run['run_id']+'/cancel', json={})
                    raise RuntimeError('One-hour verification deadline exceeded')
            (args.output/'result.json').write_text(json.dumps(run, ensure_ascii=False, indent=2))
            for artifact in run['artifacts']:
                response = client.get(artifact['download_url'].removeprefix('/api/v1')).raise_for_status()
                (args.output/artifact['name']).write_bytes(response.content)
            project = run['project']
            print(json.dumps(dict(status=run['status'], summary=project['summary'],
                                  feedback=run['validation_feedback'], warnings=project['warnings']), ensure_ascii=False), flush=True)
            assert run['retry_of'] is None and not run['reused_stages']
            assert run['status']=='completed', 'See saved result.json for unfinished stages'
            assert project['completed_units']==project['total_units']
            assert all(f['reviewed_lines']==f['total_lines'] and not f['errors'] for f in project['files'])
            with zipfile.ZipFile(io.BytesIO((args.output/'project-results.zip').read_bytes())) as archive:
                for file in request['files']:
                    assert archive.read('original/'+file['path']).decode()==file['code']
                    assert tokens(archive.read('annotated/'+file['path']).decode())==tokens(file['code'])
                    assert 'proposed/'+file['path'] in archive.namelist()
            print('PASS: fresh run, full coverage, all exports, annotations preserve code.', flush=True)
        finally:
            write('/auth/logout', json={})


if __name__ == '__main__':
    main()
