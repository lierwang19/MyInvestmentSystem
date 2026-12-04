/**
 * Lightweight, zero-dependency, XSS-safe Markdown renderer tailored for
 * investment research & diagnosis reports (headings, GFM tables, lists,
 * blockquotes, fenced code blocks, bold/italic/code/links, and TOC extraction).
 */

export interface MarkdownTocItem {
  id: string
  level: number
  text: string
}

export interface MarkdownRenderResult {
  html: string
  toc: MarkdownTocItem[]
}

function escapeHtml(raw: string): string {
  return raw
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

function stripInlineSyntax(text: string): string {
  return text
    .replace(/`([^`]+)`/g, '$1')
    .replace(/\*\*([^*]+)\*\*/g, '$1')
    .replace(/__([^_]+)__/g, '$1')
    .replace(/\*([^*]+)\*/g, '$1')
    .replace(/~~([^~]+)~~/g, '$1')
    .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
    .trim()
}

function sanitizeLinkUrl(rawUrl: string): { href: string; external: boolean } | null {
  if (!rawUrl || /[\u0000-\u001F\u007F\\]/.test(rawUrl)) return null
  const trimmed = rawUrl.trim()
  if (!trimmed) return null
  if (/^https?:\/\//i.test(trimmed)) {
    try {
      const parsed = new URL(trimmed)
      if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
        return { href: parsed.href, external: true }
      }
    } catch {
      return null
    }
    return null
  }
  if (/^\/(?![/\\])/.test(trimmed)) {
    try {
      const parsed = new URL(trimmed, 'https://local.invalid')
      if (parsed.origin === 'https://local.invalid') {
        return { href: trimmed, external: false }
      }
    } catch {
      return null
    }
    return null
  }
  return null
}

function applyEmphasis(escaped: string): string {
  return escaped
    .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
    .replace(/__([^_]+)__/g, '<strong>$1</strong>')
    .replace(/~~([^~]+)~~/g, '<del>$1</del>')
    .replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, '$1<em>$2</em>')
}

function renderInline(raw: string): string {
  const codePlaceholders: string[] = []
  const linkPlaceholders: string[] = []

  // 0. Strip literal NUL chars so input cannot forge placeholders
  let s = raw.replace(/\u0000/g, '')

  // 1. Protect inline code spans first
  s = s.replace(/`([^`]+)`/g, (_, code: string) => {
    const idx = codePlaceholders.length
    codePlaceholders.push(`<code class="md-inline-code">${escapeHtml(code)}</code>`)
    return `\u0000CODE${idx}\u0000`
  })

  // 2. Extract and isolate links BEFORE HTML escaping / emphasis so URLs aren't mutated
  s = s.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_, label: string, url: string) => {
    const safe = sanitizeLinkUrl(url)
    if (!safe) {
      return label
    }
    const renderedLabel = applyEmphasis(escapeHtml(label)).replace(
      /\u0000CODE(\d+)\u0000/g,
      (__, cIdx: string) => codePlaceholders[Number(cIdx)] ?? '',
    )
    const target = safe.external ? ' target="_blank" rel="noopener noreferrer"' : ''
    const idx = linkPlaceholders.length
    linkPlaceholders.push(`<a href="${escapeHtml(safe.href)}"${target}>${renderedLabel}</a>`)
    return `\u0000LINK${idx}\u0000`
  })

  // 3. Escape remaining HTML
  s = escapeHtml(s)

  // 4. Bold, italic, strikethrough
  s = applyEmphasis(s)

  // 5. Restore link placeholders
  s = s.replace(/\u0000LINK(\d+)\u0000/g, (_, idx: string) => linkPlaceholders[Number(idx)] ?? '')

  // 6. Restore inline code placeholders
  s = s.replace(/\u0000CODE(\d+)\u0000/g, (_, idx: string) => codePlaceholders[Number(idx)] ?? '')
  return s
}

function splitTableRow(line: string): string[] {
  let trimmed = line.trim()
  if (trimmed.startsWith('|')) trimmed = trimmed.slice(1)
  if (trimmed.endsWith('|')) trimmed = trimmed.slice(0, -1)
  return trimmed.split('|').map((cell) => cell.trim())
}

function isTableSeparator(line: string): boolean {
  const trimmed = line.trim()
  if (!trimmed.includes('|') && !trimmed.includes('-')) return false
  const cells = splitTableRow(trimmed)
  if (cells.length === 0) return false
  return cells.every((c) => /^:?-{2,}:?$/.test(c))
}

function parseTableAlignments(line: string): Array<'left' | 'center' | 'right'> {
  return splitTableRow(line).map((c) => {
    if (c.startsWith(':') && c.endsWith(':')) return 'center'
    if (c.endsWith(':')) return 'right'
    return 'left'
  })
}

export function renderMarkdown(source: string, idPrefix = 'md-sec'): MarkdownRenderResult {
  if (!source || !source.trim()) {
    return { html: '', toc: [] }
  }

  const safePrefix = String(idPrefix || 'md-sec')
    .replace(/[^A-Za-z0-9_-]/g, '-')
    .replace(/^-+|-+$/g, '') || 'md-sec'
  const lines = source.replace(/\r\n/g, '\n').split('\n')
  const out: string[] = []
  const toc: MarkdownTocItem[] = []
  let secCounter = 0
  let i = 0

  while (i < lines.length) {
    const loopStart = i
    const line = lines[i] ?? ''
    const trimmed = line.trim()

    // Blank line
    if (!trimmed) {
      i++
      continue
    }

    // Fenced code block (3+ backticks with any info string, e.g. ```c++ or ````)
    const fenceMatch = trimmed.match(/^(`{3,})\s*(.*)$/)
    if (fenceMatch) {
      const fenceLen = (fenceMatch[1] ?? '```').length
      const lang = (fenceMatch[2] ?? '').trim()
      const closeRe = new RegExp(`^\`{${fenceLen},}\\s*$`)
      const codeLines: string[] = []
      i++
      while (i < lines.length && !closeRe.test((lines[i] ?? '').trim())) {
        codeLines.push(lines[i] ?? '')
        i++
      }
      if (i < lines.length) i++ // consume closing fence
      const langAttr = lang ? ` data-lang="${escapeHtml(lang)}"` : ''
      out.push(`<pre class="md-pre"${langAttr}><code>${escapeHtml(codeLines.join('\n'))}</code></pre>`)
      continue
    }

    // Horizontal rule
    if (/^(-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      out.push('<hr class="md-hr" />')
      i++
      continue
    }

    // Heading (# to ####)
    const headingMatch = trimmed.match(/^(#{1,4})\s+(.+?)\s*#*$/)
    if (headingMatch) {
      const level = (headingMatch[1] ?? '#').length
      const rawTitle = headingMatch[2] ?? ''
      const id = `${safePrefix}-${++secCounter}`
      const plainTitle = stripInlineSyntax(rawTitle)
      if (level === 2 || level === 3) {
        toc.push({ id, level, text: plainTitle })
      }
      out.push(`<h${level} id="${id}" class="md-h${level}">${renderInline(rawTitle)}</h${level}>`)
      i++
      continue
    }

    // Blockquote (> ...)
    if (trimmed.startsWith('>')) {
      const quoteLines: string[] = []
      while (i < lines.length && (lines[i] ?? '').trim().startsWith('>')) {
        quoteLines.push((lines[i] ?? '').trim().replace(/^>\s?/, ''))
        i++
      }
      const quoteHtml = quoteLines
        .filter((l) => l.length > 0)
        .map((l) => `<p>${renderInline(l)}</p>`)
        .join('')
      out.push(`<blockquote class="md-quote">${quoteHtml}</blockquote>`)
      continue
    }

    // GFM Table (header row + separator row)
    if (trimmed.includes('|') && i + 1 < lines.length && isTableSeparator(lines[i + 1] ?? '')) {
      const headers = splitTableRow(trimmed)
      const aligns = parseTableAlignments(lines[i + 1] ?? '')
      i += 2
      const bodyRows: string[][] = []
      while (i < lines.length) {
        const rowLine = (lines[i] ?? '').trim()
        if (!rowLine || !rowLine.includes('|')) break
        bodyRows.push(splitTableRow(rowLine))
        i++
      }
      const thHtml = headers
        .map((h, idx) => `<th style="text-align:${aligns[idx] || 'left'}">${renderInline(h)}</th>`)
        .join('')
      const trHtml = bodyRows
        .map((row) => {
          const tds = headers
            .map((_, idx) => `<td style="text-align:${aligns[idx] || 'left'}">${renderInline(row[idx] ?? '')}</td>`)
            .join('')
          return `<tr>${tds}</tr>`
        })
        .join('')
      out.push(
        `<div class="md-table-wrap"><table class="md-table"><thead><tr>${thHtml}</tr></thead><tbody>${trHtml}</tbody></table></div>`,
      )
      continue
    }

    // Unordered or Ordered List
    const ulMatch = line.match(/^(\s*)[-*+]\s+(.+)$/)
    const olMatch = line.match(/^(\s*)\d+\.\s+(.+)$/)
    if (ulMatch || olMatch) {
      const isOrdered = Boolean(olMatch)
      const tag = isOrdered ? 'ol' : 'ul'
      const items: string[] = []
      while (i < lines.length) {
        const cur = lines[i] ?? ''
        const m = isOrdered ? cur.match(/^(\s*)\d+\.\s+(.+)$/) : cur.match(/^(\s*)[-*+]\s+(.+)$/)
        if (!m) break
        const indent = (m[1] ?? '').length
        const content = renderInline(m[2] ?? '')
        if (indent >= 2 && items.length > 0) {
          items[items.length - 1] += `<div class="md-sub-item">${content}</div>`
        } else {
          items.push(content)
        }
        i++
      }
      out.push(`<${tag} class="md-list">${items.map((it) => `<li>${it}</li>`).join('')}</${tag}>`)
      continue
    }

    // Paragraph (consume until blank line or next block construct)
    const paraLines: string[] = []
    while (i < lines.length) {
      const cur = lines[i] ?? ''
      const curTrim = cur.trim()
      if (
        !curTrim ||
        curTrim.startsWith('```') ||
        curTrim.startsWith('>') ||
        /^#{1,4}\s+/.test(curTrim) ||
        /^(-{3,}|\*{3,}|_{3,})$/.test(curTrim) ||
        /^(\s*)[-*+]\s+/.test(cur) ||
        /^(\s*)\d+\.\s+/.test(cur) ||
        (curTrim.includes('|') && i + 1 < lines.length && isTableSeparator(lines[i + 1] ?? ''))
      ) {
        break
      }
      paraLines.push(renderInline(curTrim))
      i++
    }
    if (paraLines.length > 0) {
      out.push(`<p class="md-p">${paraLines.join('<br />')}</p>`)
    }

    // Safety progress guard: guarantee every outer iteration consumes at least 1 line
    if (i === loopStart) {
      out.push(`<p class="md-p">${renderInline(trimmed)}</p>`)
      i++
    }
  }

  return { html: out.join('\n'), toc }
}
