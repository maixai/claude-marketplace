import mermaid from 'mermaid'

mermaid.initialize({
  startOnLoad: false,
  securityLevel: 'strict',
  suppressErrorRendering: true,
  theme: 'dark',
  htmlLabels: false,
  layout: 'dagre',
  look: 'classic',
  flowchart: { nodeSpacing: 32, rankSpacing: 32, padding: 12, wrappingWidth: 256 },
})

export async function renderDiagram(figure: HTMLElement): Promise<void> {
  try {
    const source = figure.querySelector('code')?.textContent
    if (!source?.trim()) return

    // Keep diagram styles and markup isolated from the surrounding README.
    const { svg } = await mermaid.render('readme-diagram', source)
    const root = new DOMParser().parseFromString(svg, 'image/svg+xml').documentElement
    if (!(root instanceof SVGSVGElement)) return

    const image = new Image()
    image.alt = [root.querySelector('title')?.textContent, root.querySelector('desc')?.textContent]
      .filter(Boolean).join('：') || 'Mermaid 图表'
    const width = root.viewBox.baseVal.width
    if (width > 0) {
      // Scroll wider charts rather than shrinking their labels below a readable size.
      image.width = Math.ceil(width)
      image.style.minWidth = `${Math.ceil(width * 0.8)}px`
    }
    image.src = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`
    await image.decode()
    figure.replaceChildren(image)
  } catch {
    // Leave this block readable and continue with the next diagram.
  } finally {
    figure.removeAttribute('aria-busy')
  }
}
