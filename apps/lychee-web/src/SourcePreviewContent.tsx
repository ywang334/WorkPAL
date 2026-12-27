import { memo, useEffect, useMemo, useState, type ReactNode } from 'react';
import ReactMarkdown, { type Components } from 'react-markdown';
import { isMathNode, markdownRemarkPlugins, markdownRehypePlugins, type MarkdownNode } from './markdownMath';
import { sourceImageUrl, type FileView, type Preview } from './api/client';
import { t, useUiLocale } from './uiLocale';

export const isSourceImage = (path: string) => /\.(?:png|jpe?g|webp|gif)$/iu.test(path);
export const isSourceDocument = (path: string) => /\.(?:pdf|docx)$/iu.test(path);
export const isMarkdownSource = (path: string) => /\.md$/iu.test(path) || isSourceDocument(path);
// Keep legacy offline imports readable while native documents retain their original paths.
export const sourceDisplayPath = (path: string) => path.replace(/(\.(?:pdf|docx))\.md$/iu, '$1');

export function ConvertedDocumentNotice({ path }: { path: string }) {
  useUiLocale();
  const format = /\.(pdf|docx)(?:\.md)?$/iu.exec(path)?.[1].toLowerCase();
  if (!format) return null;
  return <span className="converted-document-notice" role="note">{format === 'pdf' ? t('PDF 解析后的 Markdown') : t('Word 解析后的 Markdown')}</span>;
}

function annotatePreviewLines(text: string, offset: number, range?: { start: number; end: number }, terms?: string[]) {
  const lines = text.split('\n');
  const searchTerms = [...new Set(terms ?? [])].filter(Boolean).sort((a, b) => b.length - a.length);
  const search = searchTerms.length ? new RegExp(`(${searchTerms.map(term => term.replace(/[.*+?^${}()|[\]\\]/gu, '\\$&')).join('|')})`, 'gu') : null;
  const highlightClass = search ? 'preview-search-highlight' : 'evidence-markdown-highlight';
  return () => (tree: MarkdownNode) => {
    const visit = (node: MarkdownNode, inheritedLine?: number, parentTag?: string) => {
      let line = node.position?.start.line ?? inheritedLine;
      if (node.tagName === 'code' && parentTag === 'pre' && line && /^\s*(?:`{3,}|~{3,})/u.test(lines[line - 1] ?? '')) line += 1;
      node.children = node.children?.flatMap((child): MarkdownNode[] => {
        const start = child.position?.start.line ?? line;
        if (isMathNode(child)) {
          const absoluteStart = start === undefined ? undefined : start + offset;
          const end = child.position?.end?.line ?? start;
          const absoluteEnd = end === undefined ? undefined : end + offset;
          const code = child.tagName === 'pre' ? child.children?.find(node => node.tagName === 'code') : child;
          const formula = code?.children?.map(node => node.value ?? '').join('') ?? '';
          if (range && absoluteStart !== undefined && absoluteEnd !== undefined && absoluteStart <= range.end && absoluteEnd >= range.start && (!search || searchTerms.some(term => formula.includes(term)))) {
            return [{
              type: 'element', tagName: 'mark', position: child.position,
              properties: { className: [highlightClass], 'data-source-line': Math.max(absoluteStart, range.start) },
              children: [child],
            }];
          }
          return [child];
        }
        if (child.type !== 'text' || start === undefined || child.value === undefined) {
          visit(child, line, node.tagName);
          return [child];
        }
        return child.value.split('\n').flatMap((value, index) => {
          const currentLine = start + index + offset;
          const content: MarkdownNode = { type: 'text', value };
          const highlighted = range && value && currentLine >= range.start && currentLine <= range.end;
          const mark = (part: string): MarkdownNode => ({
            type: 'element', tagName: 'mark',
            properties: { className: [highlightClass], 'data-source-line': currentLine },
            children: [{ type: 'text', value: part }],
          });
          let parts: MarkdownNode[] = [content];
          if (highlighted) parts = search ? value.split(search).map((part, index) => index % 2 ? mark(part) : { type: 'text', value: part }) : [mark(value)];
          return index ? [{ type: 'text', value: '\n' }, ...parts] : parts;
        });
      });
    };
    if (range) visit(tree);
    tree.children = tree.children?.map((node) => {
      if (node.type !== 'element' || !node.position) return node;
      const start = node.position.start.line + offset;
      const end = (node.position.end?.line ?? node.position.start.line) + offset;
      return {
        type: 'element', tagName: 'div', properties: { className: ['source-preview-block'] },
        children: [
          { type: 'element', tagName: 'span', properties: { className: ['source-preview-line-number'], 'aria-hidden': true }, children: [{ type: 'text', value: start === end ? String(start) : `${start}–${end}` }] },
          { type: 'element', tagName: 'div', properties: { className: ['source-preview-block-content'] }, children: [node] },
        ],
      };
    });
  };
}

export function PreviewLine({ line, children }: { line: number; children: ReactNode }) {
  return <span className="source-text-line"><span className="source-preview-line-number" aria-hidden="true">{line}</span><span>{children || ' '}</span></span>;
}

function SourceImage({ src, alt }: { src: string; alt: string }) {
  useUiLocale();
  const [failed, setFailed] = useState(false);
  useEffect(() => setFailed(false), [src]);
  return failed ? <span role="alert">{t('预览不可用')}</span> : <img className="source-preview-image" src={src} alt={alt} onError={() => setFailed(true)} />;
}

// Background status updates must not reparse long documents or remount their images.
const SourceMarkdown = memo(function SourceMarkdown({ sourceId, path, text, startLine, highlightStart, highlightEnd, highlightTerms, documentFileId, version }: { sourceId: string; path: string; text: string; startLine: number; highlightStart?: number; highlightEnd?: number; highlightTerms?: string[]; documentFileId?: string; version?: string }) {
  const components = useMemo<Components>(() => ({
    a: ({ href, children }) => <a href={href} target="_blank" rel="noreferrer noopener">{children}</a>,
    img: ({ src, alt }) => {
      if (!src || !sourceId) return <span>{alt}</span>;
      try {
        const base = new URL(documentFileId ? 'document.md' : path.split('/').map(encodeURIComponent).join('/'), 'https://source.invalid/');
        const image = new URL(src, base);
        if (image.origin !== base.origin) return <span>{alt}</span>;
        return <SourceImage src={sourceImageUrl(sourceId, decodeURIComponent(image.pathname.slice(1)), documentFileId, version)} alt={alt ?? ''} />;
      } catch { return <span>{alt}</span>; }
    },
  }), [sourceId, path, documentFileId, version]);
  const range = highlightStart !== undefined && highlightEnd !== undefined ? { start: highlightStart, end: highlightEnd } : undefined;
  return <div className="message-markdown source-preview-markdown"><ReactMarkdown remarkPlugins={markdownRemarkPlugins} rehypePlugins={[annotatePreviewLines(text, startLine - 1, range, highlightTerms), ...markdownRehypePlugins]} skipHtml components={components}>{text}</ReactMarkdown></div>;
});

export function SourcePreviewContent({ file: entry, preview, highlighted, highlightLines, highlightTerms }: { file: FileView; preview: Preview | null; highlighted: ReactNode; highlightLines?: { start: number; end: number }; highlightTerms?: string[] }) {
  const file = preview?.file ?? entry;
  if (isSourceImage(file.relative_path)) return <SourceImage src={sourceImageUrl(file.source_id, file.relative_path)} alt={file.relative_path} />;
  if (!preview) return null;
  const firstLine = preview.lines?.find((line) => typeof line.line === 'number')?.line;
  const startLine = typeof firstLine === 'number' ? firstLine : 1;
  if (!isMarkdownSource(file.relative_path)) return <pre className="preview-code">{highlighted ?? preview.text.replace(/\n$/u, '').split('\n').map((line, index) => <PreviewLine key={index} line={startLine + index}>{line}</PreviewLine>)}</pre>;
  return <SourceMarkdown sourceId={file.source_id} path={file.relative_path} text={preview.text} startLine={startLine} highlightStart={highlightLines?.start} highlightEnd={highlightLines?.end} highlightTerms={highlightTerms} documentFileId={isSourceDocument(file.relative_path) ? file.file_id : undefined} version={isSourceDocument(file.relative_path) ? file.content_hash ?? undefined : undefined} />;
}
