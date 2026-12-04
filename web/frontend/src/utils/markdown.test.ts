import { describe, it, expect } from 'vitest'
import { renderMarkdown } from './markdown'

describe('renderMarkdown security & link integrity', () => {
  it('blocks protocol-relative //, backslash /\\, and javascript: links', () => {
    const { html } = renderMarkdown(
      [
        '[proto](//evil.com/phish)',
        '[bs](/\\evil.com/phish)',
        '[js](javascript:alert(1))',
        '[ok](/holdings?l1_industry=银行)',
      ].join('\n'),
    )
    expect(html).not.toContain('evil.com')
    expect(html).not.toContain('href="//')
    expect(html).not.toContain('href="/\\')
    expect(html).not.toContain('javascript:')
    expect(html).toContain('proto')
    expect(html).toContain('<a href="/holdings?l1_industry=银行">ok</a>')
  })

  it('handles case-insensitive http(s) schemes consistently with target=_blank rel=noopener noreferrer', () => {
    const { html } = renderMarkdown('[upper](HTTP://Example.COM/path?a=1&b=2)')
    expect(html).toContain('target="_blank" rel="noopener noreferrer"')
    expect(html).toContain('href="http://example.com/path?a=1&amp;b=2"')
  })

  it('preserves emphasis characters inside link hrefs without corrupting attributes', () => {
    const { html } = renderMarkdown('[**加粗** `code`](https://example.com/a__b__c/*x*?k=1)')
    expect(html).toContain(
      '<a href="https://example.com/a__b__c/*x*?k=1" target="_blank" rel="noopener noreferrer"><strong>加粗</strong> <code class="md-inline-code">code</code></a>',
    )
  })

  it('sanitizes heading idPrefix and escapes raw HTML payloads', () => {
    const { html, toc } = renderMarkdown('## <script>alert(1)</script> 结论', 'p" onclick="alert(1)')
    expect(html).not.toContain('<script>')
    expect(html).toContain('&lt;script&gt;alert(1)&lt;/script&gt;')
    expect(html).not.toContain('onclick="alert')
    expect(toc[0]?.id).toMatch(/^[A-Za-z0-9_-]+-\d+$/)
  })
})
