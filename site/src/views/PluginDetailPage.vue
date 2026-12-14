<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'

import PluginComponents from '../components/PluginComponents.vue'
import PluginInstallation from '../components/PluginInstallation.vue'
import PluginKeywords from '../components/PluginKeywords.vue'
import catalog from '../generated/catalog.json'
import type { MarketplaceCatalog, MarketplacePluginEntry } from '../types'

const props = defineProps<{ name: string }>()
const componentList = ref<InstanceType<typeof PluginComponents> | null>(null)
const data: MarketplaceCatalog = catalog
const repository = 'maixai/claude-marketplace'
const plugin = computed<MarketplacePluginEntry | null>(
  () => data.plugins.find((item) => item.name === props.name) ?? null,
)

function displayName(entry: MarketplacePluginEntry): string {
  return entry.displayName ?? entry.manifest?.displayName ?? entry.name
}

function description(entry: MarketplacePluginEntry): string {
  return entry.description ?? entry.manifest?.description ?? '暂无描述。'
}

function version(entry: MarketplacePluginEntry): string | null {
  return entry.version ?? entry.manifest?.version ?? null
}

function authorName(entry: MarketplacePluginEntry): string | null {
  return entry.manifest?.author?.name ?? null
}

function sourceUrl(entry: MarketplacePluginEntry): string {
  return `https://github.com/${repository}/tree/main/plugins/${entry.name}`
}

function userConfigEntries(entry: MarketplacePluginEntry) {
  return Object.entries(entry.manifest?.userConfig ?? {}).sort(
    ([, left], [, right]) => Number(right.required === true) - Number(left.required === true),
  )
}

const dateFormat = new Intl.DateTimeFormat('zh-CN', { year: 'numeric', month: '2-digit', day: '2-digit' })

const updatedDate = computed(() => {
  const value = plugin.value?.updatedAt
  if (!value) return null
  const date = new Date(value)
  return Number.isFinite(date.getTime()) ? date : null
})

const updatedLabel = computed(() => {
  if (updatedDate.value) return dateFormat.format(updatedDate.value)
  return plugin.value?.hasCommitHistory === false ? '尚未提交' : '不可用'
})

const componentSummary = computed(() => {
  const components = plugin.value?.components
  if (!components) return '—'
  const groups = [
    { label: '技能', count: components.skills.length },
    { label: '命令', count: components.commands.length },
    { label: '子代理', count: components.agents.length },
    { label: 'Hooks', count: components.hooks.length },
    { label: 'MCP', count: components.mcpServers.length },
    { label: 'LSP', count: components.lspServers.length },
  ].filter((group) => group.count > 0)
  const total = groups.reduce((sum, group) => sum + group.count, 0)
  return total === 0 ? '0' : `${total}（${groups.map((group) => `${group.label} ${group.count}`).join(' · ')}）`
})

const readmeHtml = computed(() => {
  const entry = plugin.value
  if (!entry?.readmeHtml) return ''
  const document = new DOMParser().parseFromString(entry.readmeHtml, 'text/html')
  const first = document.body.firstElementChild
  // 只在展示层去掉与页面身份区重复的首标题，不修改 README 源文件。
  if (first?.tagName === 'H1' && [displayName(entry), entry.name].includes(first.textContent?.trim() ?? '')) {
    first.remove()
  }
  const introduction = document.body.firstElementChild
  if (introduction && /^H[1-6]$/.test(introduction.tagName) && /^(使用|使用说明|使用方式|usage|how to use)$/i.test(introduction.textContent?.trim() ?? '')) {
    introduction.remove()
  }
  // 保留其余章节内容，并使 README 的最外层标题接续“使用说明”层级。
  const headings = [...document.body.querySelectorAll('h1,h2,h3,h4,h5,h6')]
  const firstLevel = Math.min(...headings.map((heading) => Number(heading.tagName.slice(1))))
  for (const heading of headings) {
    const level = Math.min(Number(heading.tagName.slice(1)) + 3 - firstLevel, 6)
    const replacement = document.createElement(`h${level}`)
    for (const attribute of heading.attributes) replacement.setAttribute(attribute.name, attribute.value)
    replacement.innerHTML = heading.innerHTML
    heading.replaceWith(replacement)
  }
  // Keep the original source as a fallback without counting diagrams as code examples.
  const examples: HTMLPreElement[] = []
  for (const pre of document.body.querySelectorAll('pre')) {
    if (!pre.querySelector('code.language-mermaid')) {
      examples.push(pre)
      continue
    }
    const figure = document.createElement('figure')
    figure.className = 'prose-diagram'
    figure.tabIndex = 0
    figure.setAttribute('aria-busy', 'true')
    pre.before(figure)
    figure.append(pre)
  }
  // Frame examples consistently without changing their code or inventing file names.
  for (const [index, pre] of examples.entries()) {
    const code = pre.querySelector('code')
    const language = [...(code?.classList ?? [])].find((name) => name.startsWith('language-'))?.slice(9) ?? ''
    const label = /^[a-z0-9_+#.-]{1,32}$/i.test(language) ? language.toUpperCase() : 'CODE'
    const panel = document.createElement('figure')
    panel.className = 'prose-code-panel'
    const header = document.createElement('figcaption')
    header.className = 'prose-code-header'
    header.id = `readme-example-${entry.name}-${index + 1}`
    const kind = document.createElement('span')
    kind.className = 'prose-code-kind'
    const symbol = document.createElement('span')
    symbol.className = 'prose-code-symbol'
    symbol.setAttribute('aria-hidden', 'true')
    symbol.textContent = label === 'TEXT' || label === 'PLAINTEXT' ? '>_' : '{ }'
    const languageLabel = document.createElement('span')
    languageLabel.textContent = label
    kind.append(symbol, languageLabel)
    const sequence = document.createElement('span')
    sequence.className = 'prose-code-sequence'
    sequence.textContent = `示例 ${String(index + 1).padStart(2, '0')}`
    header.append(kind, sequence)
    pre.tabIndex = 0
    pre.setAttribute('role', 'region')
    pre.setAttribute('aria-labelledby', header.id)
    pre.before(panel)
    panel.append(header, pre)
  }
  // Keep native table semantics while confining wide content to a focusable scroll region.
  for (const table of document.body.querySelectorAll('table')) {
    const wrapper = document.createElement('div')
    wrapper.className = 'prose-table-wrap'
    wrapper.tabIndex = 0
    wrapper.setAttribute('role', 'region')
    wrapper.setAttribute('aria-label', '使用说明表格，可横向滚动')
    table.before(wrapper)
    wrapper.appendChild(table)
  }
  return document.body.innerHTML.trim()
})

const readme = ref<HTMLElement | null>(null)
watch([readme, readmeHtml], async ([root]): Promise<void> => {
  const figures = root?.querySelectorAll<HTMLElement>('.prose-diagram[aria-busy]')
  if (!figures?.length) return

  try {
    const { renderDiagram } = await import('../readme-diagrams')
    for (const figure of figures) {
      if (!figure.isConnected) break
      await renderDiagram(figure)
    }
  } catch {
    // A failed chunk download must not hide the Markdown source.
    for (const figure of figures) figure.removeAttribute('aria-busy')
  }
}, { flush: 'post' })
</script>

<template>
  <article v-if="plugin" class="plugin-detail">
    <nav class="plugin-back" aria-label="返回市场">
      <RouterLink to="/">
        <svg class="icon" viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M19 12H5m6-6-6 6 6 6" /></svg>
        插件市场
      </RouterLink>
    </nav>

    <section class="plugin-hero" aria-label="插件概览与安装">
      <header class="plugin-identity">
        <div class="plugin-meta">
          <span class="plugin-meta-id">PLUGIN <span aria-hidden="true">/</span> {{ plugin.name }}</span>
          <span v-if="version(plugin)" class="version">v{{ version(plugin) }}</span>
        </div>
        <h1 class="plugin-title">{{ displayName(plugin) }}</h1>
        <p class="plugin-summary">{{ description(plugin) }}</p>
        <div class="plugin-attribution">
          <span v-if="authorName(plugin)" class="plugin-author"><span>作者</span>{{ authorName(plugin) }}</span>
          <a class="plugin-source" :href="sourceUrl(plugin)" target="_blank" rel="noopener noreferrer" aria-label="查看插件源码（在新标签页打开）">
            查看源码 <span aria-hidden="true">↗</span>
          </a>
        </div>
        <dl class="plugin-spec">
          <div class="plugin-spec-row">
            <dt>分类</dt>
            <dd>{{ plugin.category || '—' }}</dd>
          </div>
          <div class="plugin-spec-row plugin-spec-row--components">
            <dt>组件</dt>
            <dd>
              <a class="plugin-components-link" href="#components-heading" aria-label="跳转到包含组件" @click.prevent="componentList?.scrollToHeading()">
                {{ componentSummary }}
                <span aria-hidden="true">↓</span>
              </a>
            </dd>
          </div>
          <div class="plugin-spec-row">
            <dt>更新</dt>
            <dd>
              <time v-if="updatedDate" :datetime="updatedDate.toISOString()">{{ updatedLabel }}</time>
              <span v-else>{{ updatedLabel }}</span>
            </dd>
          </div>
        </dl>
        <PluginKeywords :keywords="plugin.manifest?.keywords ?? []" />
      </header>

      <aside class="plugin-installation" aria-label="插件安装引导">
        <PluginInstallation :steps="plugin.installation" />
      </aside>
    </section>

    <div class="plugin-body">
      <div class="plugin-reading">
        <section class="plugin-document" aria-labelledby="readme-heading">
          <h2 id="readme-heading" class="plugin-section-title">
            <svg class="icon" viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M6 3h8l4 4v14H6V3Zm8 0v5h4M9 12h6M9 16h6" /></svg>
            使用说明
          </h2>
          <!-- Raw HTML is disabled at build time. Diagrams render after the README mounts. -->
          <div v-if="readmeHtml" ref="readme" class="prose" v-html="readmeHtml"></div>
          <p v-else class="section-note">暂无额外使用说明，请参考组件介绍。</p>
        </section>

        <section v-if="userConfigEntries(plugin).length > 0" class="plugin-configuration" aria-labelledby="config-heading">
          <h2 id="config-heading" class="plugin-section-title">
            <svg class="icon" viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M4 7h8m4 0h4M4 17h4m4 0h8" /><circle cx="14" cy="7" r="2" /><circle cx="10" cy="17" r="2" /></svg>
            配置项
          </h2>
          <div class="table-wrap" tabindex="0" role="region" aria-label="插件配置项，可横向滚动">
            <table class="config-table">
              <thead><tr><th scope="col">名称</th><th scope="col">类型</th><th scope="col">必填</th><th scope="col">说明</th></tr></thead>
              <tbody>
                <tr v-for="[key, field] in userConfigEntries(plugin)" :key="key">
                  <td><code>{{ key }}</code></td>
                  <td>{{ field.type ?? 'string' }}</td>
                  <td><span :class="{ 'required-label': field.required }">{{ field.required ? '必填' : '可选' }}</span></td>
                  <td>{{ field.description ?? field.title ?? '' }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </section>
      </div>

      <PluginComponents :key="plugin.name" ref="componentList" class="plugin-component-pane" :components="plugin.components" />
    </div>
  </article>

  <section v-else class="not-found" aria-labelledby="plugin-missing-heading">
    <p class="eyebrow">PLUGIN NOT FOUND</p>
    <h1 id="plugin-missing-heading" class="page-title">没有找到这个插件</h1>
    <p class="lead">市场中没有名为 <code>{{ props.name }}</code> 的插件，请返回列表重新选择。</p>
    <RouterLink class="button button--primary" to="/">返回插件列表 <span aria-hidden="true">→</span></RouterLink>
  </section>
</template>
