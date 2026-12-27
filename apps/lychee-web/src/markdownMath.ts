import type { Options } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import remarkMath from 'remark-math';
import rehypeKatex from 'rehype-katex';
import 'katex/dist/katex.min.css';

export interface MarkdownNode {
  type: string;
  tagName?: string;
  value?: string;
  position?: { start: { line: number; offset?: number }; end?: { line: number } };
  data?: Record<string, unknown>;
  properties?: Record<string, unknown>;
  children?: MarkdownNode[];
}

function mathClasses(node: MarkdownNode): string[] {
  const classes = node.properties?.className;
  return Array.isArray(classes) ? classes.filter((value): value is string => typeof value === 'string') : [];
}

export function isMathNode(node: MarkdownNode): boolean {
  return mathClasses(node).some(value => ['language-math', 'math-inline', 'math-display'].includes(value))
    || (node.tagName === 'pre' && !!node.children?.some(isMathNode));
}

// Docling can export aligned rows without an enclosing LaTeX environment.
// Normalize only the rendered tree; source text, versions and line positions stay intact.
function standaloneDisplayMath() {
  return (tree: MarkdownNode, file: { value: unknown }) => {
    const source = String(file.value);
    const visit = (node: MarkdownNode, parent?: MarkdownNode) => {
      const offset = node.position?.start.offset;
      if (node.type === 'inlineMath' && parent?.type === 'paragraph' && parent.children?.length === 1
        && offset !== undefined && source.slice(offset, offset + 2) === '$$') {
        node.data = { ...node.data, hProperties: { className: ['language-math', 'math-display'] } };
      }
      node.children?.forEach(child => visit(child, node));
    };
    visit(tree);
  };
}

function mathLayout() {
  return (tree: MarkdownNode) => {
    const visit = (node: MarkdownNode) => {
      const classes = mathClasses(node);
      if (classes.includes('math-display') || (classes.includes('language-math') && !classes.includes('math-inline'))) {
        for (const child of node.children ?? []) {
          if (child.type === 'text' && child.value && /&|\\\\/u.test(child.value) && !/\\begin\s*\{/u.test(child.value)) {
            child.value = `\\begin{aligned}${child.value}\\end{aligned}`;
          }
        }
      }
      node.children?.forEach(visit);
    };
    visit(tree);
  };
}

export const markdownRemarkPlugins: NonNullable<Options['remarkPlugins']> = [remarkGfm, remarkMath, standaloneDisplayMath];
export const markdownRehypePlugins: NonNullable<Options['rehypePlugins']> = [
  mathLayout,
  [rehypeKatex, { trust: false, strict: 'ignore', maxExpand: 1000, maxSize: 100 }],
];
