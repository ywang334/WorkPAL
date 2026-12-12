"""Authenticated, bounded project imports; archives are decoded in the office worker."""

import asyncio
import json
import sys
import tempfile
from pathlib import Path, PurePosixPath

from fastapi import Depends, UploadFile
from pydantic import ValidationError

from packages.adapters.office_limits import file_bytes, tool_seconds
from packages.adapters.st_project import decode_source
from packages.contracts.st_code import STProjectImport, STStart
from packages.domain.core import DomainError
from packages.workpal import configuration


async def import_project(uploads):
    sources, warnings, total = [], [], 0
    with tempfile.TemporaryDirectory(prefix='st-project-') as directory:
        root = Path(directory)
        for index, upload in enumerate(uploads):
            name = upload.filename or ''
            path = root / f'input-{index}{PurePosixPath(name).suffix.lower()}'
            with path.open('wb') as stream:
                while chunk := await upload.read(65536):
                    total += len(chunk)
                    if total > file_bytes():
                        raise DomainError('ST_IMPORT_TOO_LARGE', '项目上传合计超过站点上限，请分批导入', 413)
                    stream.write(chunk)
            if path.suffix in {'.zip', '.rar'}:
                out = root / f'out-{index}'
                out.mkdir()
                process = await asyncio.create_subprocess_exec(sys.executable, '-m', 'packages.adapters.office_worker',
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                    cwd=str(Path(__file__).resolve().parents[2]))
                try:
                    raw, _ = await asyncio.wait_for(process.communicate(json.dumps(dict(tool='extract_archive', arguments={},
                        paths={'file_id':str(path)}, output=str(out))).encode()), tool_seconds("extract_archive"))
                except (TimeoutError, asyncio.CancelledError):
                    if process.returncode is None:
                        process.kill()
                        await process.wait()
                    raise
                if process.returncode or len(raw) > 2_000_000:
                    raise DomainError('ST_IMPORT_INVALID', '压缩包解码失败或超过资源限制', 422)
                data = json.loads(raw)
                if data.get('error'):
                    raise DomainError('ST_IMPORT_INVALID', data['error'], 422)
                for member, artifact in zip(data['result']['members'], data['artifacts']):
                    name = member['source_path']
                    if PurePosixPath(name).suffix.lower() not in {'.st', '.scl', '.txt'}:
                        warnings.append('未导入非源码文件：' + name)
                        continue
                    target = Path(artifact['path'])
                    if not target.resolve().is_relative_to(out.resolve()) or target.is_symlink():
                        raise DomainError('ST_IMPORT_INVALID', '解压输出路径无效', 422)
                    sources.append(decode_source(target.read_bytes(), name))
            elif path.suffix in {'.st', '.scl', '.txt'}:
                sources.append(decode_source(path.read_bytes(), name))
            else:
                raise DomainError('ST_IMPORT_INVALID', '请选择 .st、.scl、.txt 源码或 ZIP/RAR 项目压缩包', 422)
    try:
        if not sources:
            raise ValueError('压缩包中没有 .st/.scl/.txt 源码')
        STStart(schema_version='1.0', files=sources)
    except ValueError as exc:
        raise DomainError('ST_IMPORT_INVALID', str(exc)[:1200], 422) from None
    return STProjectImport(schema_version='1.0', files=sources, warnings=warnings)


def install_import_route(app, writer):
    @app.post('/api/v1/st-project/import', response_model=STProjectImport)
    async def import_source(files: list[UploadFile], auth=Depends(writer)):
        try:
            if len(files) > configuration()["workflows"]["st_files"]:
                raise DomainError('ST_IMPORT_TOO_LARGE', '文件数量超过站点上限，请分批导入', 422)
            return await import_project(files)
        except ValidationError as exc:
            message = '; '.join(error['msg'] for error in exc.errors(include_input=False)[:3])
            raise DomainError('ST_IMPORT_INVALID', message, 422) from None
        except TimeoutError:
            raise DomainError('ST_IMPORT_TIMEOUT', '项目解压超过60秒，请拆分压缩包', 422) from None
        finally:
            for file in files:
                await file.close()
