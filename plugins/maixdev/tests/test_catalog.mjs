import assert from 'node:assert/strict'
import { readFile, readdir, stat } from 'node:fs/promises'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { test } from 'node:test'

import { collectComponents, parseFrontmatter } from '../../../site/scripts/collect-plugins.ts'

const PLUGIN = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const ROOT = resolve(PLUGIN, '../..')

async function json(path) {
  return JSON.parse(await readFile(path, 'utf8'))
}

const team = [
  ['teamdev-architect', 'fable'],
  ['teamdev-architecture-reviewer-feasibility', 'opus'],
  ['teamdev-architecture-reviewer-impact', 'opus'],
  ['teamdev-architecture-reviewer-requirements', 'opus'],
  ['teamdev-code-reviewer', 'fable'],
  ['teamdev-developer', 'sonnet'],
  ['teamdev-task-planner', 'fable'],
  ['teamdev-test-developer', 'opus'],
  ['teamdev-test-runner', 'haiku'],
]

test('real maixdev entry includes both skills, thirteen agents, one hook group and two MCP servers', async () => {
  const marketplace = await json(join(ROOT, '.claude-plugin/marketplace.json'))
  const entries = marketplace.plugins.filter((entry) => entry.name === 'maixdev')
  assert.equal(entries.length, 1)
  assert.equal(entries[0].source, './plugins/maixdev')
  const components = await collectComponents(PLUGIN, 'maixdev')
  assert.deepEqual(components.skills.map((item) => item.name), ['fastdev', 'teamdev'])
  assert.deepEqual(components.agents.map((item) => [item.name, item.model]), [
    ['design-reviewer', 'opus'], ['developer', 'sonnet'], ['reviewer', 'opus'], ...team, ['test-developer', 'opus'],
  ])
  assert.equal(components.hooks.length, 1)
  assert.deepEqual(components.hooks[0].events, ['PreToolUse', 'SubagentStart'])
  assert.ok(components.hooks[0].description)
  assert.deepEqual(components.commands, [])
  assert.deepEqual(components.mcpServers, [{ name: 'context7' }, { name: 'tavily' }])
  assert.equal(Object.values(components).reduce((count, items) => count + items.length, 0), 18)
})

test('native configuration and explicit main-session entry retain the approved defaults', async () => {
  const manifest = await json(join(PLUGIN, '.claude-plugin/plugin.json'))
  assert.equal(manifest.name, 'maixdev')
  assert.equal(manifest.displayName, 'MaixDev')
  assert.equal(manifest.userConfig.docs_base_dir.type, 'string')
  assert.equal(manifest.userConfig.docs_base_dir.default, 'documents')
  assert.match(manifest.userConfig.docs_base_dir.description, /documents/)
  const skill = parseFrontmatter(await readFile(join(PLUGIN, 'skills/fastdev/SKILL.md'), 'utf8'), 'fastdev')
  assert.equal(skill['disable-model-invocation'], true)
  assert.equal(skill.context, undefined)
  assert.equal(skill.model, undefined)
  for (const name of ['design-reviewer', 'developer', 'test-developer', 'reviewer']) {
    const agent = parseFrontmatter(await readFile(join(PLUGIN, `agents/${name}.md`), 'utf8'), name)
    assert.equal(agent.effort, undefined)
    assert.equal(agent.hooks, undefined)
    assert.equal(agent.mcpServers, undefined)
    assert.equal(agent.permissionMode, undefined)
    if (name === 'developer') assert.equal(agent.tools, undefined)
    else if (name === 'design-reviewer') {
      assert.match(agent.tools, /Read/)
      assert.doesNotMatch(agent.tools, /Write|Edit|Bash|SendMessage/)
    } else assert.match(agent.tools, /SendMessage/)
  }
})

test('hook declaration explicitly requests failure blocking without claiming host execution', async () => {
  const config = await json(join(PLUGIN, 'hooks/hooks.json'))
  const pre = config.hooks.PreToolUse[0]
  assert.equal(pre.matcher, 'Write|Edit')
  assert.equal(pre.hooks[0].type, 'command')
  assert.equal(pre.hooks[0].onFailure, 'block')
  assert.equal(pre.hooks[0].timeout, 10)
  assert.equal(pre.hooks[0].command, 'python3 -I "${CLAUDE_PLUGIN_ROOT}/scripts/guard.py" hook')
  assert.equal(config.hooks.SubagentStart[0].hooks[0].command, 'python3 -I "${CLAUDE_PLUGIN_ROOT}/scripts/guard.py" observe')
})

test('teamdev is explicit, with isolated role names, precise hook matching and restricted tools', async () => {
  const entry = await readFile(join(PLUGIN, 'skills/teamdev/SKILL.md'), 'utf8')
  const skill = parseFrontmatter(entry, 'teamdev')
  assert.equal(skill.name, 'teamdev')
  assert.equal(skill['disable-model-invocation'], true)
  for (const field of ['context', 'model', 'effort', 'allowed-tools']) assert.equal(skill[field], undefined)
  const { hooks } = await json(join(PLUGIN, 'hooks/hooks.json'))
  const start = new RegExp(hooks.SubagentStart[1].matcher)
  const check = hooks.PreToolUse[1]
  assert.equal(check.hooks[0].onFailure, 'block')
  assert.equal(check.hooks[0].timeout, 10)
  for (const tool of ['Edit', 'Write']) assert.match(tool, new RegExp(check.matcher))
  for (const group of [hooks.SubagentStart[1], check]) assert.match(group.hooks[0].command, /scripts\/teamdev\//)
  for (const other of ['maixdev:developer', 'maixdev:teamdev-unknown', 'other:teamdev-developer']) {
    assert.doesNotMatch(other, start)
  }
  for (const [name, model] of team) {
    const text = await readFile(join(PLUGIN, `agents/${name}.md`), 'utf8')
    const role = parseFrontmatter(text, name)
    assert.equal(role.name, name)
    assert.equal(role.model, model)
    assert.equal(role.background, true)
    for (const field of ['hooks', 'mcpServers', 'permissionMode', 'effort']) assert.equal(role[field], undefined)
    assert.match(`maixdev:${name}`, start)
    assert.doesNotMatch(`maixdev:${name}-extra`, start)
    assert.doesNotMatch(`other:maixdev:${name}`, start)
    const expected = ['Read', 'Grep', 'Glob', 'Write', 'Edit', 'ToolSearch', 'SendMessage', 'WebSearch', 'WebFetch',
      'mcp__plugin_maixdev_context7__resolve-library-id', 'mcp__plugin_maixdev_context7__query-docs',
      'mcp__plugin_maixdev_tavily__tavily_search', 'mcp__plugin_maixdev_tavily__tavily_extract']
    if (name === 'teamdev-test-runner') expected.push('Bash', 'mcp__chrome-devtools__*')
    assert.deepEqual(role.tools.split(/,\s*/).sort(), expected.sort(), name)
    assert.ok(entry.includes(`maixdev:${name}`), name)
    assert.doesNotMatch(text, /skills\/fastdev|scripts\/guard\.py/)
  }
})

test('teamdev requires both a verified report and a summary, without bypassing tool denials', async () => {
  const protocol = await readFile(join(PLUGIN, 'skills/teamdev/references/report-delivery.md'), 'utf8')
  assert.match(protocol, /Do NOT Write report\/summary\/findings\/analysis \.md files\..*the parent agent reads your text output, not files you create\./)
  assert.match(protocol, /两条通道的分工/)
  assert.match(protocol, /Write.*完整报告.*精确绝对路径.*Read 回读.*存在且非空/)
  assert.match(protocol, /Subagent hand-back.*只给摘要.*结论.*计数或证据.*产出物路径.*缺口/)
  assert.match(protocol, /不是二选一/)
  assert.match(protocol, /前提在 teamdev 不成立.*Main.*盘上文件.*以本协议为准/)
  assert.match(protocol, /原样引用拒绝文本.*工具名与错误消息.*blocked.*不得用 Bash 或其他工具绕过/)
})

test('each teamdev role states its authorized report paths and delivery rules immediately after the title', async () => {
  const paths = {
    'teamdev-architect': ['architecture.md', 'research/response-<版>.md'],
    'teamdev-architecture-reviewer-feasibility': ['reviews/<版>/feasibility.md'],
    'teamdev-architecture-reviewer-impact': ['reviews/<版>/impact.md'],
    'teamdev-architecture-reviewer-requirements': ['reviews/<版>/requirements.md'],
    'teamdev-code-reviewer': ['reviews/code-<轮次>.md'],
    'teamdev-developer': ['issues/<编号>/question.md'],
    'teamdev-task-planner': ['tasks.md'],
    'teamdev-test-developer': ['issues/<编号>/decision-<版>.md'],
    'teamdev-test-runner': ['verification/<请求编号>/<阶段>.md'],
  }
  const protocol = await readFile(join(PLUGIN, 'skills/teamdev/references/report-delivery.md'), 'utf8')
  for (const [name] of team) {
    const text = await readFile(join(PLUGIN, `agents/${name}.md`), 'utf8')
    const section = text.match(/^# .+\r?\n\r?\n## 产出物写路径（强制）\r?\n\r?\n([^\r\n]+)/m)?.[1]
    assert.ok(section, name)
    const row = protocol.split('\n').find((line) => line.includes(`\`${name}\``))
    for (const path of paths[name]) {
      assert.ok(section.includes(`\`${path}\``), `${name}: ${path}`)
      assert.ok(row?.includes(`\`${path}\``), `report-delivery.md: ${name}: ${path}`)
    }
    assert.match(section, /必须用 Write 落盘.*Main 指定的精确绝对路径.*Read 回读.*存在且非空/, name)
    assert.match(section, /hand-back 只回摘要/, name)
    assert.match(section, /内置.*不要写 report\/summary\/findings\/analysis \.md.*前提在 teamdev 不成立.*Main 会读文件/, name)
    assert.match(section, /以\[[^\]]+\]\(\.\.\/skills\/teamdev\/references\/report-delivery\.md\)为准/, name)
    assert.match(section, /Write 被工具层拒绝.*原样引用拒绝文本.*返回 `blocked`.*不得用 Bash 绕过/, name)
    if (name === 'teamdev-test-runner') assert.match(section, /预检拒绝.*阻塞报告/)
  }
})

test('local Markdown links point to real plugin resources', async () => {
  async function walk(directory) {
    for (const entry of await readdir(directory, { withFileTypes: true })) {
      const path = join(directory, entry.name)
      if (entry.isDirectory()) await walk(path)
      else if (entry.name.endsWith('.md')) {
        const content = await readFile(path, 'utf8')
        for (const match of content.matchAll(/\[[^\]]+\]\(([^)]+)\)/g)) {
          const target = match[1]
          if (target.startsWith('https://') || target.startsWith('#')) continue
          assert.ok((await stat(resolve(dirname(path), target.split('#')[0]))).isFile(), `${path}: ${target}`)
        }
      }
    }
  }
  await walk(PLUGIN)
})
