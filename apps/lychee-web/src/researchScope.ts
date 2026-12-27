import type { DirectoryScope, Workspace } from './api/client';

export function effectiveResearchScopes(workspace: Workspace): DirectoryScope[] {
  const scopes = workspace.directory_scopes ?? [];
  const exclusive = scopes.filter(scope => scope.exclusive);
  return exclusive.length ? exclusive : scopes;
}

export function researchScopeKey(workspace: Workspace | null | undefined): string {
  if (!workspace) return '';
  return JSON.stringify([workspace.scope_locked, effectiveResearchScopes(workspace).map(scope => ({
    directory_ref: scope.directory_ref, file_ref: scope.file_ref ?? null,
    recursive: scope.recursive, suffixes: scope.suffixes,
  }))]);
}

export function fileInResearchScope(
  workspace: Workspace | null | undefined,
  file: { file_id: string; source_id: string; relative_path: string },
  defaultSourceId?: string | null,
): boolean | null {
  if (!workspace) return null;
  const scopes = effectiveResearchScopes(workspace);
  if (!scopes.length) return workspace.scope_locked ? true : defaultSourceId ? file.source_id === defaultSourceId : null;
  return scopes.some(scope => {
    if (scope.directory_ref.source_id !== file.source_id) return false;
    if (scope.suffixes.length && !scope.suffixes.some(suffix => file.relative_path.toLowerCase().endsWith(suffix))) return false;
    if (scope.file_ref) return scope.file_ref.file_id === file.file_id;
    const path = scope.directory_ref.relative_path;
    const prefix = path ? `${path}/` : '';
    if (!file.relative_path.startsWith(prefix)) return false;
    return scope.recursive || !file.relative_path.slice(prefix.length).includes('/');
  });
}

// Keep the ancestors of selected paths visible so that a lazily loaded tree can
// still reach selected folders and individual files.
export function directoryInResearchScope(
  workspace: Workspace | null | undefined, sourceId: string, path: string,
): boolean {
  if (!workspace) return true;
  const scopes = effectiveResearchScopes(workspace);
  if (!scopes.length) return true;
  return scopes.some(scope => {
    if (scope.directory_ref.source_id !== sourceId) return false;
    const selected = scope.directory_ref.relative_path;
    if (scope.file_ref) return selected.startsWith(`${path}/`);
    if (selected === path || selected.startsWith(`${path}/`)) return true;
    return scope.recursive && (!selected || path.startsWith(`${selected}/`));
  });
}
