"""Protocol fixtures for project tests; never used by production adapters."""

from packages.contracts.st_code import STProjectChunkResult, STProjectIntegration, STProjectRepair


def generated(schema, payload):
    actions = payload['actions']
    if schema is STProjectChunkResult:
        comments = ([{'line':payload['line_start'], 'text':'项目分块注释'}] if 'comment' in actions else [])
        return schema(chunk_id=payload['chunk_id'], source_sha256=payload['source_sha256'],
                      findings=[], comments=comments, assumptions=[])
    if schema is STProjectRepair:
        return schema(chunk_id=payload['chunk_id'], source_sha256=payload['source_sha256'], edits=[])
    if schema is STProjectIntegration:
        tests = [dict(title='工程扫描边界', paths=[payload['path']], preconditions='在目标 IDE 导入工程，复位实例。',
                      steps=['执行正常输入及边界输入的连续扫描。'], expected='结果符合原始计算和边界约定。',
                      related_bug_ids=[])] if 'test' in actions else []
        return schema(summary='项目协议测试结果', findings=[], tests=tests, assumptions=[])
    raise AssertionError(schema)
