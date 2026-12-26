import { avatar, icon } from './icons.js'

const shell = document.querySelector('#shell')
const overlay = document.querySelector('#overlay')
const live = Boolean(document.documentElement.dataset.live)
const api = live ? '/api/live' : '/api/demo'
const storageKey = live ? 'sc-live' : 'sc-demo'
let viewer = ''
let currentQuery = ''
let liveProject
let refreshing = false
let lastUpdated = 0
const escapeText = text => text.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;')
  .replaceAll('"', '&quot;').replaceAll("'", '&#39;')
const parseView = text => JSON.parse(text, (key, value) => typeof value === 'string' ? escapeText(value) : value)
const savedKey = () => live ? `${storageKey}:${viewer}:${project.id}` : `${storageKey}:${project.id}`
const labels = {
  home: '项目概览', work: '工作进度', designs: '设计演进', docs: '项目知识',
  members: '团队成员', methods: '个人蒸馏', activity: '最近动态', saved: '我的收藏', feedback: '同步给我',
  changes: '改动文件',
}
const intentTypes = {
  bug_diagnosis: { label: 'Bug 诊断', icon: 'bug', problem: '实际表现', goal: '预期表现' },
  experience_optimization: { label: '体验优化', icon: 'methods', problem: '当前体验', goal: '优化目标' },
  new_feature_design: { label: '新功能设计', icon: 'designs', problem: '用户需求', goal: '目标玩法' },
  feasibility_validation: { label: '可行性验证', icon: 'lens', problem: '待验证问题', goal: '验证目标' },
  general_intent: { label: '跨端协作', icon: 'feedback', problem: '协作背景', goal: '协作诉求' },
}
const feedbackFilters = { all: '全部', unread: '未读', ...Object.fromEntries(Object.entries(intentTypes).map(([key, info]) => [key, info.label])) }
const materialLabels = { image: '图片', video: '视频', document: '网页' }
const counts = { work: '工作项', designs: live ? '设计主题' : '设计方案', docs: '项目知识', methods: '个人蒸馏' }
const knowledgeTypes = {
  project_skill: { label: 'Skill', icon: 'skill' },
  project_rule: { label: 'Rules', icon: 'rules' },
  project_workflow: { label: 'Workflow', icon: 'workflow' },
  document: { label: '文档', icon: 'docs' },
  unknown: { label: '未知', icon: 'help' },
}
const handbookTypes = {
  user_lexicon_entry: { label: '个人术语', icon: 'terms', prompt: '语境含义', action: '如何确认' },
  user_judgment_lens: { label: '判断框架', icon: 'lens', prompt: '优先考虑', action: '如何权衡' },
  user_method_playbook: { label: '工作方法', icon: 'methods', prompt: '操作步骤', action: '如何检查结果' },
  user_collaboration_protocol: { label: '协作约定', icon: 'talk', prompt: '沟通重点', action: '建议做法' },
}
const libraries = { docs: knowledgeTypes, methods: handbookTypes }
const knowledgeType = item => Object.hasOwn(libraries[item.kind], item.resource_type) ? item.resource_type : 'unknown'
const typeInfo = item => libraries[item.kind]?.[knowledgeType(item)] || knowledgeTypes.unknown
const confidence = item => item.inferred ? '系统推断' : '本人确认'
const kinds = Object.keys(counts)
const colors = ['violet', 'blue', 'amber', 'teal', 'rose']
const statuses = ['进行中', '已阻塞', '待验证', '待开始', '已完成']
const byKind = kind => project.items.filter(item => item.kind === kind)
function designGroups(items) {
  const groups = new Map()
  for (const item of items) {
    const id = item.design_group || item.id
    const group = groups.get(id) || []
    group.push(item)
    groups.set(id, group)
  }
  return [...groups.values()].map(rows => {
    const main = rows.find(row => row.snapshot) || rows[0]
    return {...main, editions: rows}
  })
}
const member = id => project.members.find(person => person.id === id)
const group = id => project.groups.find(module => module.id === id)
const groupItems = id => project.items.filter(item => item.group === id)
const recent = () => live ? project.items.filter(item => item.date).map(item => ({...item, action: `更新了${counts[item.kind]}`})) : project.items.filter(item => item.action)
const pageIcon = (page, size) => icon(page === 'members' ? 'users' : page, size)
const pageLink = (page, params = '') => `#${project.id}/${page}${params ? '?' + params : ''}`
const shortDate = item => item.date.slice(5, 10).replace('-', '.')
const pageSize = 12
const positions = new Map()
history.scrollRestoration = 'manual'
let projects, project, page, params
let bookmarks = new Set()
let toastTimer
let lastView = ''
let currentItem
let currentDocument
let showingChanges = false
let originalRequest
let mailbox = null
let inboxLoading = false
let changesData = null
let changesLoading = false
let changesProjectId = ''
const changesFilter = { user: '', repo: '', overlapOnly: false, allRepos: false, showNoise: false, query: '' }
const readReceipts = new Set()
const incoming = (entry = project) => mailbox?.projects[entry.id] || []
const records = () => [...project.items, ...project.members, ...incoming()]
const receiptKey = (item, entry) => `${storageKey}:read:${mailbox.viewer}:${entry.id}:${item.id}:${item.revision}`
const senderOf = item => member(item.owner) || {title: item.sender, avatar: 0}
const unread = (item, entry = project) => !readReceipts.has(receiptKey(item, entry))
const pending = (entry = project) => incoming(entry).filter(item => unread(item, entry))

function markRead(items) {
  for (const item of items) {
    const key = receiptKey(item, project)
    if (readReceipts.has(key)) continue
    readReceipts.add(key)
    try {
      localStorage.setItem(key, '1')
    } catch {
      notify('已读状态仅保留到本次页面关闭')
    }
  }
}

function unreadCount(entry = project) {
  const total = pending(entry).length
  return total ? `<span class="unread-count" aria-label="${total} 条未读">${total}</span>` : ''
}

function refreshIndicators() {
  if (overlay.open) {
    overlay.dataset.refreshInbox = 'true'
    if (overlay.querySelector('.inbox-preview, .inbox-link')) notifications()
  }
  if (!currentItem && !overlay.open && ['feedback', 'designs', 'saved'].includes(page)) {
    render()
    return
  }
  const counter = shell.querySelector('.inbox-counter')
  if (counter) counter.innerHTML = unreadCount()
  const bell = shell.querySelector('.bell')
  if (bell) {
    bell.classList.toggle('has-news', pending().length > 0)
    bell.setAttribute('aria-label', `通知，${pending().length} 条未读事项`)
  }
}

async function loadInbox() {
  if (inboxLoading) return
  inboxLoading = true
  try {
    const response = await fetch(api + '/inbox', {signal: AbortSignal.timeout(8000)})
    if (live && response.status === 401) return endSession()
    if (!response.ok) throw Error('Inbox unavailable')
    const next = parseView(await response.text())
    if (live && (next.viewer !== viewer || !Object.hasOwn(next.projects, liveProject.id))) return location.reload()
    if (JSON.stringify(next) === JSON.stringify(mailbox)) return
    mailbox = next
    for (const entry of projects) {
      for (const item of incoming(entry)) {
        const key = receiptKey(item, entry)
        try {
          if (localStorage.getItem(key) === '1') readReceipts.add(key)
        } catch {
          break
        }
      }
    }
    if (project) refreshIndicators()
  } catch {
    if (live) mailbox = null
    if (project) notify('暂时无法刷新收件箱，请稍后重试')
  } finally {
    inboxLoading = false
  }
}

function notify(text) {
  const toast = document.querySelector('#toast')
  if (overlay.open) overlay.append(toast)
  toast.textContent = text
  toast.classList.add('show')
  clearTimeout(toastTimer)
  toastTimer = setTimeout(() => toast.classList.remove('show'), 2300)
}

function detailLink(item, original = false) {
  const query = new URLSearchParams(params)
  query.set('item', item.id)
  if (original) query.set('view', 'source')
  return pageLink(page, query.toString())
}

function navSection(title, pages) {
  return `<div class="nav-group"><h3>${title}</h3>${pages.map(key =>
    `<a href="${pageLink(key)}" ${page === key ? 'aria-current="page"' : ''} title="${labels[key]}">
      ${pageIcon(key, 19)}<span>${labels[key]}</span>${key === 'feedback' ? `<span class="inbox-counter">${unreadCount()}</span>` : ''}</a>`).join('')}</div>`
}

function frame(content) {
  return `<button class="scrim" data-action="nav" aria-label="收起菜单"></button>
    <aside class="sidebar">
      <a class="brand" href="${pageLink('home')}"><img src="/mark.svg" alt="">Shared Context</a>
      <button class="switcher" data-action="switch" title="切换项目">
        <span class="thumbnail ${project.id}"></span><strong>${project.name}</strong>${icon('switch', 16)}
      </button>
      <nav>
        ${navSection('工作空间', ['home', 'work', 'designs', 'feedback', 'changes', 'docs', 'members'])}
        ${navSection('团队空间', ['methods', 'activity', 'saved'])}
      </nav>
      <div class="sidebar-footer">
        <button data-action="brief" title="模块接手简报">${icon('docs')}<span>模块简报</span></button>
        ${live ? '<button data-action="diagnostics" title="系统诊断与成本"><span>系统诊断</span></button>' : ''}
        ${live ? '<button data-action="logout">退出登录</button>' : ''}
        <button data-action="help" title="使用帮助">${icon('help')}<span>使用帮助</span></button>
        <div class="demo-label"><i></i><span>${live ? '中央服 · 闭环治理' : '演示环境 · 只读'}</span></div>
      </div>
    </aside>
    <div class="workspace">
      <header>
        <button class="square" data-action="nav" aria-label="切换侧栏">${icon('panel', 19)}</button>
        <div class="breadcrumbs"><a href="${pageLink('home')}">${project.name}</a>${icon('right', 14)}<b>${labels[page]}</b></div>
        <button class="search" data-action="search" aria-label="搜索当前项目">${icon('search')}<span>搜索工作项、知识、成员…</span><kbd>Ctrl K</kbd></button>
        ${live ? `<button class="square refresh" data-action="refresh-project" aria-label="刷新项目数据"
          title="刷新项目数据 · 上次获取 ${new Date(lastUpdated).toLocaleTimeString()}" ${refreshing ? 'disabled' : ''}>${icon('refresh', 18)}</button>` : ''}
        <button class="square bell ${pending().length ? 'has-news' : ''}" data-action="news" aria-label="通知，${pending().length} 条未读事项">${icon('bell', 20)}</button>
        <a class="profile" href="${detailLink(project.members[0])}" title="当前成员">${avatar(project.members[0], 32)}<span>${project.members[0].title}</span></a>
      </header>
      <main>${content}</main>
    </div>`
}

function hero() {
  if (live) return `<section class="hero"><h1>${project.name}</h1><p class="milestone">
    ${project.governance === 'public' ? '公共项目' : '私有治理项目'} · 当前授权视图</p>
    <div class="hero-actions">
      <a href="${pageLink('members')}" class="people">${icon('users')}查看相关成员 ${icon('right', 14)}</a>
      <button class="people brief-btn" data-action="brief">${icon('docs')}模块接手简报 ${icon('right', 14)}</button>
    </div></section>`
  return `<section class="hero ${project.id}">
    <div class="hero-title"><h1>${project.name}</h1><span class="live"><i></i>进行中</span></div>
    <div class="milestone"><span>${icon('flag', 16)}${project.milestone}</span><em></em><span>${icon('calendar', 16)}${project.dates}</span></div>
    <a class="people" href="${pageLink('members')}">
      <div>${project.members.slice(0, 5).map(person => avatar(person, 29)).join('')}</div>
      ${project.members.length} 位成员 ${icon('right', 14)}
    </a>
  </section>`
}

function sparkline(items, kind) {
  const daily = Array.from({length: 18}, (_, day) =>
    items.filter(item => Number(item.date.slice(8, 10)) === day + 1).length)
  const values = daily.map((value, index) => value + (daily[index - 1] || 0) + (daily[index - 2] || 0))
  const max = Math.max(1, ...values)
  const points = values.map((value, index) => [index * 6, 35 - value / max * 28])
  const path = points.slice(1).reduce((curve, [left, top], index) =>
    `${curve} C${left-3} ${points[index][1]} ${left-3} ${top} ${left} ${top}`, `M0 ${points[0][1]}`)
  return `<svg class="spark" viewBox="-1 0 105 43" role="img" aria-label="12 月 1 日至 18 日滚动三天内更新的记录数">
    <title>每个日期及前两天内有更新的记录数</title>
    <defs><linearGradient id="${kind}" x2="0" y2="1"><stop stop-color="currentColor" stop-opacity=".24"/><stop offset="1" stop-color="currentColor" stop-opacity="0"/></linearGradient></defs>
    <path d="${path} V43 H0Z" fill="url(#${kind})"/><path d="${path}" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/>
  </svg>`
}

function metrics() {
  return `<div class="metrics">${kinds.map((kind, index) => {
    const items = live && kind === 'designs' ? designGroups(byKind(kind)) : byKind(kind)
    const latest = items.filter(item => item.date >= '2026-12-12').length
    return `<a class="card metric ${colors[index]}" href="${pageLink(kind)}">
      <div class="metric-label"><span class="glyph">${icon(kind, 18)}</span>${counts[kind]}</div>
      <div class="stat"><strong>${items.length}</strong><span>${live ? '本次查询' : `近 7 天更新 ${latest} 项`}</span></div>
      ${live ? '' : sparkline(items, kind)}
    </a>`
  }).join('')}</div>`
}

function sectionHeading(title, target) {
  return `<div class="section-heading"><h2>${title}</h2><a href="${pageLink(target)}">查看全部 ${icon('right', 14)}</a></div>`
}

function progress() {
  return `<section class="card progress">${sectionHeading('工作进度', 'work')}
    <div class="module-row columns"><span>功能模块</span><span>完成进度</span><span>已完成 / 总数</span><span>负责人</span></div>
    ${project.groups.map((module, index) => {
      const tasks = groupItems(module.id).filter(item => item.kind === 'work')
      const completed = tasks.filter(item => item.status === '已完成').length
      const percent = Math.round(completed / tasks.length * 100)
      const lead = member(module.owner)
      return `<a href="${pageLink('work', 'group=' + module.id)}" class="module-row ${colors[index]}">
        <span><span class="glyph">${icon(module.icon, 17)}</span>${module.name}</span>
        <span class="bar-cell"><span class="track"><i style="width:${percent}%"></i></span>${percent}%</span>
        <span>${completed} / ${tasks.length}</span><span title="${lead.title}">${avatar(lead, 28)}</span>
      </a>`
    }).join('')}
  </section>`
}

function activity(entries) {
  return `<div class="events">${entries.map(item => {
    const person = member(item.owner)
    return `<a class="event" href="${detailLink(item)}">${avatar(person, 34)}
      <span><span class="event-line"><strong>${person.title}</strong>${item.action}<time>${shortDate(item) === '12.18' ? item.date.slice(11) : shortDate(item)}</time></span>
      <span class="event-title">${item.title}</span></span></a>`
  }).join('')}</div>`
}

function overview() {
  const blocked = byKind('work').filter(item => item.status === '已阻塞')
  if (live) return `${hero()}${metrics()}${designInboxLink()}
    <section class="card attention">${sectionHeading('近期更新', 'activity')}
    <div class="compact-grid">${recent().slice(0, 6).map(itemCard).join('') || empty('暂无可见更新。')}</div></section>
    ${blocked.length ? `<section class="card attention">${sectionHeading('已阻塞的工作', 'work')}
    <div class="compact-grid">${blocked.slice(0, 4).map(itemCard).join('')}</div></section>` : ''}`
  return `${hero()}${metrics()}
    <div class="panels">${progress()}
      <section class="card feed">${sectionHeading('最近动态', 'activity')}${activity(recent().slice(0, 5))}</section>
    </div>
    <section class="card attention"><div class="section-heading"><h2>需要关注 <small>${blocked.length}</small></h2>
      <a href="${pageLink('work', 'status=已阻塞')}">查看阻塞项 ${icon('right', 14)}</a></div>
      <div class="compact-grid">${blocked.slice(0, 4).map(itemCard).join('')}</div></section>`
}

function badge(item) {
  if (item.kind === 'feedback') {
    const type = intentTypes[item.intent_type]
    return `<span class="knowledge-type ${item.intent_type}">${icon(type.icon, 15)}${type.label}</span>`
  }
  if (item.status) return `<span class="badge status-${statuses.indexOf(item.status)}">${item.status}</span>`
  if (item.editions?.length > 1) return `<span class="badge blue">设计主题</span>`
  if (live && item.kind === 'designs') return `<span class="badge blue">${item.resource_type === 'design_evolution' ? '演进记录' : '设计方案'}</span>`
  if (libraries[item.kind]) {
    const type = knowledgeType(item)
    const { label, icon: symbol } = typeInfo(item)
    return `<span class="knowledge-type ${type}">${icon(symbol, 16)}${label}</span>`
  }
  return `<span class="badge ${colors[kinds.indexOf(item.kind)]}">${counts[item.kind]}</span>`
}

function itemRow(item) {
  if (item.kind === 'members') return `<a class="item-row" href="${detailLink(item)}">${avatar(item, 32)}
    <span class="row-title">${item.title}</span><span>${item.role}</span>${icon('right', 15)}</a>`
  const person = senderOf(item)
  return `<a class="item-row" href="${detailLink(item)}">${badge(item)}
    <span class="row-title">${item.title}</span><span class="row-module">${item.context || group(item.group).name}</span>
    <span class="author">${avatar(person, 23)}${person.title}</span><time>${shortDate(item)}</time>${icon('right', 15)}</a>`
}

function empty(message) {
  return `<div class="empty">${icon('layers', 30)}<p>${message}</p></div>`
}

function groupSelect() {
  if (live) return ''
  const active = params.get('group')
  return `<select id="group" aria-label="按模块筛选"><option value="">全部模块</option>
    ${project.groups.map(module => `<option value="${module.id}" ${active === module.id ? 'selected' : ''}>${module.name}</option>`).join('')}
  </select>`
}

const inboxStatuses = { pending: '待处理', acknowledged: '已确认', resolved: '已解决' }

function inboxStatusBadge(item) {
  const st = item.recipient_status || 'pending'
  return `<span class="inbox-status status-${st}">${inboxStatuses[st] || '待处理'}</span>`
}

function itemCard(item) {
  if (item.kind === 'feedback') {
    const sender = senderOf(item)
    return `<a class="card knowledge-card feedback-card" href="${detailLink(item)}">
      <div class="knowledge-top">${badge(item)}${live ? inboxStatusBadge(item) : `<span>${item.context || group(item.group).name}</span>`}</div>
      <h2>${unread(item) ? '<i class="unread-dot" aria-label="未读"></i>' : ''}${item.title}</h2>
      <p>${item.text}</p>
      ${item.material_kinds?.length ? `<div class="material-kinds">${item.material_kinds.map(kind =>
        `<span>${icon(kind, 14)}${materialLabels[kind]}</span>`).join('')}</div>` : ''}
      <div class="knowledge-footer"><span>${avatar(sender, 24)}${sender.title} 同步给我</span><time>${item.date.slice(5)}</time></div>
    </a>`
  }
  if (item.kind === 'members') return `<a class="card member-card" href="${detailLink(item)}">${avatar(item, 54)}
    <div><h2>${item.title}</h2><span>${item.role}</span></div><p>${item.text}</p></a>`
  const author = member(item.owner)
  const module = group(item.group)
  const personal = item.kind === 'methods'
  const status = personal ? `<span class="provenance ${item.inferred ? 'inferred' : ''}">${confidence(item)}</span>`
    : item.kind === 'docs' && item.extra ? `<span class="availability">${item.extra === '摘要' ? '仅摘要' : '来源离线'}</span>`
      : item.source_format ? `<span class="source-hint">${icon('docs', 14)}可读原文</span>` : ''
  const compact = item.kind === 'work' || page === 'activity'
  const context = item.editions?.length > 1
    ? [item.editions.filter(row => row.snapshot).length + ' 条演进', item.editions.filter(row => !row.snapshot).length + ' 份方案'].join(' · ')
    : item.documents?.length ? `${item.documents.length} 份${item.snapshot ? '历史引用' : '关联文档'}`
      : item.filename || item.context || icon(module.icon, 15) + module.name
  return `<a class="card knowledge-card ${compact ? 'compact-card' : ''}" href="${detailLink(item)}${item.snapshot ? '&view=changes' : ''}">
    <div class="knowledge-top">${badge(item)}<span>${context}</span></div>
    <h2>${item.title}</h2>${!compact || (item.status === '已阻塞' && page !== 'activity') ? `<p>${item.text}</p>` : ''}
    <div class="knowledge-footer">
      <span>${avatar(author, 24)}${author.title}${page === 'activity' ? ' ' + item.action : ''}</span>
      ${page === 'activity' ? '' : status}
      <time title="${item.date} 更新">${page === 'activity' ? item.date.slice(5) : shortDate(item)}</time>
    </div>
  </a>`
}

function cardGrid(items, message = '没有符合条件的内容，可以切换模块或筛选条件。') {
  if (!items.length) return `<div class="card">${empty(message)}
    ${params.toString() ? `<a class="reset-filters" href="${pageLink(page)}">清除筛选</a>` : ''}</div>`
  const total = Math.ceil(items.length / pageSize)
  const index = Math.min(Number(params.get('p')) || 1, total)
  const start = (index - 1) * pageSize
  const link = number => {
    const query = new URLSearchParams(params)
    if (number > 1) query.set('p', number)
    else query.delete('p')
    return pageLink(page, query.toString())
  }
  const pager = total > 1 ? `<nav class="pagination" aria-label="翻页"><span>共 ${items.length} 条</span>
    ${index > 1 ? `<a href="${link(index - 1)}">上一页</a>` : ''}
    <b>${index} / ${total}</b>${index < total ? `<a href="${link(index + 1)}">下一页</a>` : ''}</nav>` : ''
  const grid = ['work', 'activity'].includes(page) ? 'compact-grid' : 'knowledge-grid'
  return `${pager}<div class="${grid}">${items.slice(start, start + pageSize).map(itemCard).join('')}</div>`
}

function handbookPeople() {
  const active = params.get('owner')
  const ownerLink = id => {
    const query = new URLSearchParams(params)
    query.delete('p')
    if (id) query.set('owner', id)
    else query.delete('owner')
    return pageLink('methods', query.toString())
  }
  const everyone = `<a href="${ownerLink()}" ${!active ? 'aria-current="page"' : ''}>
    <span class="everyone">${icon('users', 22)}</span>全部成员</a>`
  const people = project.members.map(person => `<a href="${ownerLink(person.id)}"
    ${active === person.id ? 'aria-current="page"' : ''} title="${person.role}">
    ${avatar(person, 38)}<span>${person.title}${person === project.members[0] ? '（我）' : ''}</span></a>`).join('')
  const owner = member(active)
  return `<section class="card handbook">
    <nav aria-label="按成员查看个人蒸馏">${everyone}${people}</nav>
    <div class="handbook-info">${owner ? `<a href="${detailLink(owner)}">${owner.title} · ${owner.role} ${icon('right', 14)}</a>` : ''}
      <span>仅展示共享卡片。系统推断的内容建议向本人确认。</span>
    </div>
  </section>`
}

function knowledgeLibrary(items) {
  const active = params.get('type') || ''
  const personal = page === 'methods'
  const tabs = [['', { label: '全部' }], ...Object.entries(libraries[page])].map(([type, info]) => {
    const total = type ? items.filter(item => knowledgeType(item) === type).length : items.length
    const query = new URLSearchParams(params)
    query.delete('p')
    if (type) query.set('type', type)
    else query.delete('type')
    return `<a href="${pageLink(page, query.toString())}" ${type === active ? 'aria-current="page"' : ''}>
      ${info.label}<span>${total}</span></a>`
  }).join('')
  const visible = items.filter(item => !active || knowledgeType(item) === active)
  return `${personal ? handbookPeople() : ''}<div class="knowledge-filters">
      <nav aria-label="按知识类型筛选">${tabs}</nav>${groupSelect()}
    </div>
    ${cardGrid(visible, personal ? '当前条件下没有可见的蒸馏卡片。' : '当前模块下没有此类型的知识。')}`
}

function filters(items) {
  const hasStatus = page === 'work'
  const active = params.get('group')
  return `<div class="knowledge-filters">
    ${hasStatus ? `<nav aria-label="按工作状态筛选">${['全部', ...statuses].map(status => {
      const total = items.filter(item => status === '全部' || item.status === status).length
      const query = new URLSearchParams()
      if (active) query.set('group', active)
      if (status !== '全部') query.set('status', status)
      return `<a href="${pageLink(page, query.toString())}" ${(params.get('status') || '全部') === status ? 'aria-current="page"' : ''}>${status}<span>${total}</span></a>`
    }).join('')}</nav>` : `<b>共 ${items.length} 条</b>`}
    ${groupSelect()}</div>`
}

function feedbackList() {
  if (!mailbox) return `<div class="card empty">暂时无法读取收件箱。<button data-action="refresh-inbox">重新加载</button></div>`
  const active = params.get('filter') || 'all'
  const select = key => incoming().filter(item =>
    key === 'all' || (key === 'unread' ? unread(item) : item.intent_type === key))
  const tabs = Object.entries(feedbackFilters).map(([key, title]) => `
    <a href="${pageLink('feedback', key === 'all' ? '' : 'filter=' + key)}" ${active === key ? 'aria-current="page"' : ''}>
      ${title}<span>${select(key).length}</span></a>`).join('')
  return `<div class="knowledge-filters inbox-filters">
    <nav aria-label="筛选同步给我的内容">${tabs}</nav>
    <button data-action="read-all" ${pending().length ? '' : 'disabled'}>${icon('check', 16)}全部标为已读</button>
  </div>${cardGrid(select(active), active === 'unread' ? '当前项目的同步事项都已读完。' : '暂无同步给你的内容。')}`
}

function designInboxLink() {
  return `<a class="card inbox-link" href="${pageLink('feedback')}">
    <span class="glyph violet">${icon('feedback', 19)}</span>
    同步给我的事项 ${unreadCount()}${icon('right', 16)}
  </a>`
}

function formatRelativeEpoch(epoch) {
  const ts = Number(epoch || 0)
  if (!ts) return '—'
  const diff = Math.max(0, Math.floor(Date.now() / 1000 - ts))
  if (diff < 60) return '刚刚'
  if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`
  if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`
  return `${Math.floor(diff / 86400)} 天前`
}

async function loadChangedFiles(silent = false) {
  if (!live || !project) return
  if (changesLoading) return
  changesLoading = true
  const pid = project.id
  if (!silent && page === 'changes') render()
  try {
    const args = new URLSearchParams({ project: pid, include_stale: '1' })
    if (changesFilter.allRepos) args.set('all_repos', '1')
    const res = await fetch(`${api}/changes?${args}`, { cache: 'no-store', signal: AbortSignal.timeout(10000) })
    if (res.status === 401) return endSession()
    if (!res.ok) throw Error('changes_unavailable')
    changesData = await res.json()
    changesProjectId = pid
  } catch {
    if (!silent) notify('暂时无法加载改动文件列表，请稍后重试')
  } finally {
    changesLoading = false
    if (page === 'changes' && !currentItem && !overlay.open) render()
  }
}

async function mutateChangedFile(payload, successMsg) {
  if (!live || !project) return false
  try {
    const res = await sessionRequest('changes/mutate', payload)
    if (res.status === 401) return endSession(), false
    const body = await res.json().catch(() => ({}))
    if (!res.ok || (body.status && body.status !== 'ok')) {
      notify(body.error || body.reason || '操作失败，请刷新后重试')
      return false
    }
    notify(successMsg)
    await loadChangedFiles(true)
    return true
  } catch {
    notify('操作未完成，请检查中央服连接后重试')
    return false
  }
}

function showAddChangedFileDialog() {
  if (!live || !project) return
  const existingRepos = (changesData?.repos || []).map(r => ({
    repo_key: r.repo_key || '',
    repo_name: r.repo_name || '',
    primary_root: r.primary_root || r.repo_name || '',
    branch: (r.branches && r.branches[0]) || 'main',
    origin_url: r.origin_url || '',
  }))
  const repoOptions = [
    ...existingRepos.map((r, i) => `<option value="${i}">${escapeText(r.repo_name)} · ${escapeText(r.primary_root)}</option>`),
    '<option value="__custom__">+ 自定义新的 Git 根目录…</option>',
  ].join('')
  const defaultCustom = existingRepos.length === 0
  showDialog(
    '手动登记改动文件',
    `<form class="changes-form" id="addChangedFileForm">
      <label>所属 Git 根目录
        <select name="repo_choice" id="addRepoChoice">${repoOptions}</select>
      </label>
      <div id="customRepoFields" class="${defaultCustom ? '' : 'hidden'}">
        <label>Git 根目录路径或名称
          <input name="repo_root" type="text" placeholder="例如 F:/project/qz_luaworkspace 或 qz_config" maxlength="240">
        </label>
        <div class="changes-form-row">
          <label>仓库显示名（可选）
            <input name="repo_name" type="text" placeholder="例如 qz_config" maxlength="100">
          </label>
          <label>分支（可选）
            <input name="branch" type="text" value="main" maxlength="80">
          </label>
        </div>
      </div>
      <label>变更类型
        <select name="change_kind">
          <option value="M">M · 修改</option>
          <option value="A">A · 新增</option>
          <option value="D">D · 删除</option>
        </select>
      </label>
      <label>仓库内相对文件路径（支持一次粘贴多行）
        <textarea name="rel_paths" rows="5" required placeholder="例如：\nAssets/Scripts/Battle/Skill.lua\nTables/Item.xlsx"></textarea>
      </label>
      <p class="changes-form-hint">手动登记的文件仅归属你本人账号，随时可在列表中移除，72 小时无续期自动过期。</p>
      <div class="changes-form-actions">
        <button type="button" class="pill-btn" data-action="close">取消</button>
        <button type="submit" class="pill-btn accent">${icon('plus', 14)}确认添加</button>
      </div>
    </form>`,
    'search-dialog'
  )
  const form = overlay.querySelector('#addChangedFileForm')
  const choice = overlay.querySelector('#addRepoChoice')
  const customBox = overlay.querySelector('#customRepoFields')
  choice.onchange = () => {
    customBox.classList.toggle('hidden', choice.value !== '__custom__')
  }
  form.onsubmit = async event => {
    event.preventDefault()
    const rawLines = String(form.elements.rel_paths.value || '')
      .split(/\r?\n/)
      .map(s => s.trim())
      .filter(Boolean)
    if (!rawLines.length) return notify('请至少填写一个相对文件路径')
    const payload = {
      action: 'add_file',
      project_id: project.id,
      change_kind: form.elements.change_kind.value || 'M',
      rel_paths: rawLines,
    }
    if (choice.value === '__custom__') {
      const rootVal = String(form.elements.repo_root.value || '').trim()
      const nameVal = String(form.elements.repo_name.value || '').trim()
      if (!rootVal && !nameVal) return notify('请填写 Git 根目录路径或仓库名')
      payload.repo_root = rootVal
      payload.repo_name = nameVal || rootVal.replace(/\\/g, '/').split('/').filter(Boolean).pop() || project.name
      payload.branch = String(form.elements.branch.value || 'main').trim() || 'main'
    } else {
      const picked = existingRepos[Number(choice.value)]
      if (picked) {
        payload.repo_key = picked.repo_key
        payload.repo_name = picked.repo_name
        payload.repo_root = picked.primary_root
        payload.origin_url = picked.origin_url
        payload.branch = picked.branch
      }
    }
    const submitBtn = form.querySelector('button[type=submit]')
    submitBtn.disabled = true
    const ok = await mutateChangedFile(payload, `已登记 ${rawLines.length} 个改动文件`)
    submitBtn.disabled = false
    if (ok) closeDialog()
  }
}

function changesView() {
  if (!live) {
    return `<div class="card empty">${empty('改动文件视图仅在连接中央服的真实工作空间中可用，用于实时查看团队成员按 Git 根目录分组的本地活跃改动与冲突预警。')}</div>`
  }
  if (changesLoading && (!changesData || changesProjectId !== project.id)) {
    return `<div class="card empty"><p class="loading">正在获取本项目各成员的改动文件…</p></div>`
  }
  const data = (changesProjectId === project.id && changesData) || {
    repos: [], users: [], suppressed: [], summary: { total_files: 0, total_repos: 0, overlap_files: 0, my_files: 0, suppressed_count: 0 },
  }
  const reposAll = data.repos || []
  const usersAll = data.users || []
  const suppressedAll = data.suppressed || []
  const summary = data.summary || {}

  if (changesFilter.repo && !reposAll.some(r => r.repo_key === changesFilter.repo)) {
    changesFilter.repo = ''
  }
  if (changesFilter.user && changesFilter.user !== viewer && !usersAll.some(u => u.user_id === changesFilter.user)) {
    changesFilter.user = ''
  }

  const kw = changesFilter.query.trim().toLowerCase()
  const visibleRepos = []
  const noiseOnlyRepos = []
  let foldedNoiseTotal = 0
  for (const repo of reposAll) {
    if (changesFilter.repo && repo.repo_key !== changesFilter.repo) continue
    const matchedFiles = (repo.files || []).filter(f => {
      if (changesFilter.user && f.user_id !== changesFilter.user) return false
      if (changesFilter.overlapOnly && !(f.overlap_count > 1)) return false
      if (kw) {
        const hay = `${f.rel_path} ${f.display_name} ${f.user_id} ${f.repo_root || ''} ${f.branch || ''} ${f.meta_tag || ''}`.toLowerCase()
        if (!hay.includes(kw)) return false
      }
      return true
    })
    if (!matchedFiles.length) continue
    const mainFiles = changesFilter.showNoise ? matchedFiles : matchedFiles.filter(f => !f.auto_noise_suspect)
    const noiseFiles = changesFilter.showNoise ? [] : matchedFiles.filter(f => f.auto_noise_suspect)
    foldedNoiseTotal += noiseFiles.length
    if (mainFiles.length) {
      visibleRepos.push({ ...repo, visibleFiles: mainFiles, foldedNoiseFiles: noiseFiles })
    } else if (noiseFiles.length) {
      noiseOnlyRepos.push({ ...repo, foldedNoiseFiles: noiseFiles })
    }
  }

  const hotnessLabel = { hot: '活跃', warm: '今日', stale: '陈旧' }
  const provLabel = { agent_touched: 'AI 改动', manual_web: '手动登记', substantive_local: '本地改动' }
  const noiseReasonLabel = {
    crowd_auto_dirty: '多人公共自动生成',
    meta_guid_only: '孤立 GUID 重写',
    meta_empty_folder: '空目录自动 .meta',
  }
  const effectiveTotal = changesFilter.showNoise
    ? Number(summary.total_files || 0)
    : Number(summary.substantive_files ?? summary.total_files ?? 0)
  const effectiveMine = changesFilter.showNoise
    ? Number(summary.my_files || 0)
    : Number(summary.my_substantive_files ?? summary.my_files ?? 0)
  const totalNoiseCount = Number(summary.auto_noise_files || 0)

  const userPills = [
    `<button class="pill-btn ${!changesFilter.user ? 'active' : ''}" data-action="changes-user" data-user="">全部成员 <b>${effectiveTotal}</b></button>`,
    `<button class="pill-btn ${changesFilter.user === viewer ? 'active' : ''}" data-action="changes-user" data-user="${escapeText(viewer)}">只看我 <b>${effectiveMine}</b></button>`,
    ...usersAll
      .filter(u => u.user_id !== viewer)
      .map(u => {
        const cnt = changesFilter.showNoise ? Number(u.file_count || 0) : Number(u.substantive_file_count ?? u.file_count ?? 0)
        return `<button class="pill-btn ${changesFilter.user === u.user_id ? 'active' : ''}" data-action="changes-user" data-user="${escapeText(u.user_id)}">
        <i class="chg-dot ${u.online ? 'online' : 'offline'}"></i>${escapeText(u.display_name || u.user_id)} <b>${cnt}</b></button>`
      }),
  ].join('')

  const repoSelectHtml = `<select id="changesRepoSelect" class="changes-select" aria-label="按 Git 根目录筛选">
    <option value="">全部 Git 根目录 (${reposAll.length})</option>
    ${reposAll.map(r => {
      const cnt = changesFilter.showNoise ? Number(r.file_count || 0) : Number(r.substantive_count ?? r.file_count ?? 0)
      return `<option value="${escapeText(r.repo_key)}" ${changesFilter.repo === r.repo_key ? 'selected' : ''}>${escapeText(r.repo_name)} · ${escapeText(r.primary_root)} (${cnt})</option>`
    }).join('')}
  </select>`

  const noiseStat = totalNoiseCount > 0 ? `<span class="chg-stat-muted">已折叠 <b>${totalNoiseCount}</b> 个疑似自动生成</span>` : ''
  const noiseToggleBtn = totalNoiseCount > 0
    ? `<button class="pill-btn ${changesFilter.showNoise ? 'active' : ''}" data-action="changes-noise" title="展开或折叠 Unity 重复 GUID / 多人公共自动生成文件">展开疑似自动生成 (${totalNoiseCount})</button>`
    : ''

  const toolbar = `<section class="card changes-toolbar">
    <div class="changes-stats">
      <span>共 <b>${effectiveTotal}</b> 个有效改动</span>
      <span><b>${Number(changesFilter.showNoise ? (summary.total_repos || 0) : (summary.substantive_repos ?? summary.total_repos ?? 0))}</b> 个 Git 根目录</span>
      <span class="${summary.overlap_files ? 'chg-stat-warn' : ''}"><b>${Number(summary.overlap_files || 0)}</b> 处多人撞车</span>
      ${noiseStat}
      <div class="changes-toolbar-actions">
        <button class="pill-btn" data-action="changes-refresh">${icon('refresh', 14)}刷新</button>
        <button class="pill-btn accent" data-action="changes-add">${icon('plus', 14)}添加改动文件</button>
      </div>
    </div>
    <div class="changes-people" aria-label="按成员筛选改动文件">${userPills}</div>
    <div class="changes-controls">
      ${repoSelectHtml}
      <button class="pill-btn ${changesFilter.overlapOnly ? 'active' : ''}" data-action="changes-overlap">⚠ 仅看多人撞车</button>
      ${noiseToggleBtn}
      <button class="pill-btn ${changesFilter.allRepos ? 'active' : ''}" data-action="changes-all-repos" title="跨当前账号已授权的全部项目/仓库查看">全部已授权仓库</button>
      <input id="changesPathSearch" class="changes-search" type="search" value="${escapeText(changesFilter.query)}" placeholder="按路径、成员或分支过滤…" autocomplete="off">
    </div>
  </section>`

  const renderFileRow = (repo, f, rootDisplay) => {
    const kindCls = f.change_kind === 'A' ? 'add' : f.change_kind === 'D' ? 'del' : 'mod'
    const others = (f.overlap_others || []).map(p => escapeText(p.display_name || p.user_id)).join('、')
    const overlapTag = f.overlap_count > 1 ? `<span class="chg-tag warn" title="与 ${others} 重合">⚠ ${f.overlap_count}人撞车${others ? `（${others}）` : ''}</span>` : ''
    const excelTag = f.is_excel ? '<span class="chg-tag excel">Excel表</span>' : ''
    const metaTag = f.meta_tag ? `<span class="chg-tag meta">${escapeText(f.meta_tag)}</span>` : ''
    const noiseTag = f.auto_noise_suspect ? `<span class="chg-tag noise">疑似自动生成·${noiseReasonLabel[f.auto_noise_reason] || '引擎噪声'}</span>` : ''
    const provTag = `<span class="chg-tag prov-${escapeText(f.provenance)}">${provLabel[f.provenance] || '本地改动'}</span>`
    const hotTag = `<span class="chg-hot ${escapeText(f.hotness)}">${hotnessLabel[f.hotness] || f.hotness}</span>`
    const userRootSub = f.repo_root && f.repo_root !== rootDisplay ? `<small class="chg-user-root">${escapeText(f.repo_root)}</small>` : ''
    const opCell = f.is_owner
      ? `<button class="pill-btn danger chg-del-btn" data-action="changes-remove" data-repo="${escapeText(repo.repo_key)}" data-path="${escapeText(f.rel_path)}" title="从改动列表移除（误上传时可用）">${icon('trash', 13)}移除</button>`
      : '<span class="chg-readonly">—</span>'
    const rowCls = [f.overlap_count > 1 ? 'is-overlap' : '', f.auto_noise_suspect ? 'is-noise' : ''].filter(Boolean).join(' ')
    return `<tr class="${rowCls}">
      <td class="chg-path-cell">
        <span class="chg-kind ${kindCls}">${escapeText(f.change_kind)}</span>
        <code class="chg-relpath">${escapeText(f.rel_path)}</code>
        <span class="chg-tags">${overlapTag}${noiseTag}${excelTag}${metaTag}${provTag}</span>
      </td>
      <td class="chg-user-cell">
        <span><i class="chg-dot ${f.online ? 'online' : 'offline'}"></i>${escapeText(f.display_name)}${f.is_owner ? '（我）' : ''}</span>
        ${userRootSub}
      </td>
      <td class="chg-branch-cell"><span>${escapeText(f.branch || 'HEAD')}</span></td>
      <td class="chg-time-cell">${hotTag}<small>${formatRelativeEpoch(f.mtime_epoch)}</small></td>
      <td class="chg-op-cell">${opCell}</td>
    </tr>`
  }

  const repoCards = visibleRepos.length ? visibleRepos.map(repo => {
    const roots = repo.repo_roots || []
    const rootDisplay = repo.primary_root || repo.repo_name
    const multiRootsHint = roots.length > 1 ? `<div class="changes-repo-sub">多机根目录：${roots.map(r => `<code>${escapeText(r)}</code>`).join(' · ')}</div>` : ''
    const originHint = repo.origin_url ? `<span class="changes-origin">${escapeText(repo.origin_url)}</span>` : ''
    const branchPills = (repo.branches || []).map(b => `<span class="chg-branch">${escapeText(b)}</span>`).join('')
    const overlapBadge = repo.overlap_file_count ? `<span class="chg-overlap-pill">⚠ ${repo.overlap_file_count} 处撞车</span>` : ''
    const ownInRepo = repo.visibleFiles.some(f => f.is_owner) || (repo.foldedNoiseFiles || []).some(f => f.is_owner)
    const rows = repo.visibleFiles.map(f => renderFileRow(repo, f, rootDisplay)).join('')
    const inlineNoiseFold = (repo.foldedNoiseFiles || []).length ? `<details class="changes-noise-inline">
      <summary>已折叠疑似自动生成 / 引擎噪声 · ${repo.foldedNoiseFiles.length} 个文件（不计入多人撞车）</summary>
      <div class="changes-table-wrap">
        <table class="changes-table">
          <tbody>${repo.foldedNoiseFiles.map(f => renderFileRow(repo, f, rootDisplay)).join('')}</tbody>
        </table>
      </div>
    </details>` : ''
    return `<section class="card changes-repo-card">
      <div class="changes-repo-head">
        <div class="changes-repo-title">
          <span class="glyph blue">${icon('folder', 18)}</span>
          <div>
            <div class="changes-repo-name">
              <strong>${escapeText(repo.repo_name)}</strong>
              <code class="changes-root-path">${escapeText(rootDisplay)}</code>
              ${branchPills}${overlapBadge}
            </div>
            ${originHint}${multiRootsHint}
          </div>
        </div>
        <div class="changes-repo-right">
          <span class="changes-repo-count">${repo.visibleFiles.length} 个有效文件${(repo.foldedNoiseFiles || []).length ? `（+${repo.foldedNoiseFiles.length} 噪声已折叠）` : ''}</span>
          ${ownInRepo ? `<button class="pill-btn danger" data-action="changes-clear-repo" data-repo="${escapeText(repo.repo_key)}" data-name="${escapeText(repo.repo_name)}">${icon('trash', 13)}清空我在本仓</button>` : ''}
        </div>
      </div>
      <div class="changes-table-wrap">
        <table class="changes-table">
          <thead><tr><th>改动文件</th><th>成员</th><th>分支</th><th>活跃度</th><th>本人管理</th></tr></thead>
          <tbody>${rows}</tbody>
        </table>
      </div>
      ${inlineNoiseFold}
    </section>`
  }).join('') : `<div class="card">${empty(
    noiseOnlyRepos.length
      ? `当前没有业务有效改动（另有 ${foldedNoiseTotal} 个疑似引擎自动生成文件已折叠在下方）。`
      : reposAll.length
        ? '当前筛选条件下没有匹配的改动文件。'
        : '当前项目暂无成员上报本地改动文件。可等待本机插件自动同步，或点击右上角「添加改动文件」手动登记。'
  )}</div>`

  const noiseOnlySection = noiseOnlyRepos.length ? `<details class="card changes-noise-section">
    <summary>疑似引擎 / 自动生成改动 · ${noiseOnlyRepos.reduce((s, r) => s + r.foldedNoiseFiles.length, 0)} 个文件（来自 ${noiseOnlyRepos.length} 个纯噪声仓库，默认折叠且不计入撞车）</summary>
    <div class="changes-noise-groups">
      ${noiseOnlyRepos.map(repo => {
        const rootDisplay = repo.primary_root || repo.repo_name
        const ownInRepo = repo.foldedNoiseFiles.some(f => f.is_owner)
        return `<div class="changes-noise-repo">
          <div class="changes-noise-repo-head">
            <div><strong>${escapeText(repo.repo_name)}</strong> <code class="changes-root-mini">${escapeText(rootDisplay)}</code> · ${repo.foldedNoiseFiles.length} 个文件</div>
            ${ownInRepo ? `<button class="pill-btn danger chg-del-btn" data-action="changes-clear-repo" data-repo="${escapeText(repo.repo_key)}" data-name="${escapeText(repo.repo_name)}">${icon('trash', 13)}清空我在本仓</button>` : ''}
          </div>
          <div class="changes-table-wrap">
            <table class="changes-table">
              <tbody>${repo.foldedNoiseFiles.map(f => renderFileRow(repo, f, rootDisplay)).join('')}</tbody>
            </table>
          </div>
        </div>`
      }).join('')}
    </div>
  </details>` : ''

  const suppressedBox = suppressedAll.length ? `<details class="card changes-suppressed">
    <summary>我已移除/忽略的误上传文件 · ${suppressedAll.length} 条（7 天内不会自动重传，重新编辑后自动恢复）</summary>
    <ul>${suppressedAll.map(item => `<li>
      <div><strong>${escapeText(item.repo_name)}</strong>${item.repo_root ? ` <code class="changes-root-mini">${escapeText(item.repo_root)}</code>` : ''} · <code>${escapeText(item.rel_path)}</code></div>
      <button class="pill-btn" data-action="changes-restore" data-repo="${escapeText(item.repo_key)}" data-path="${escapeText(item.rel_path)}">恢复追踪</button>
    </li>`).join('')}</ul>
  </details>` : ''

  return `${toolbar}${repoCards}${noiseOnlySection}${suppressedBox}`
}

function listing() {
  let content
  if (page === 'feedback') {
    content = feedbackList()
  } else if (page === 'changes') {
    content = changesView()
  } else if (page === 'members') {
    content = cardGrid(project.members)
  } else if (page === 'activity') {
    content = cardGrid(recent(), '暂无可见动态。')
  } else if (live && page === 'designs') {
    const rows = byKind('designs')
    const groups = designGroups(rows)
    content = `<div class="knowledge-filters"><b>${groups.length} 个设计主题 · ${rows.filter(row => row.snapshot).length} 条演进 · ${rows.filter(row => !row.snapshot).length} 份方案</b></div>${cardGrid(groups, '当前项目暂无可见的设计记录。')}`
  } else if (page === 'saved') {
    const items = records().filter(item => bookmarks.has(item.id))
    content = cardGrid(items, '在详情页点击收藏图标，即可在此浏览器中快速访问。')
  } else {
    const items = byKind(page).filter(item => (!params.has('group') || item.group === params.get('group'))
      && (!params.has('owner') || item.owner === params.get('owner')))
    const filtered = items.filter(item => !params.has('status') || item.status === params.get('status'))
    content = libraries[page] ? knowledgeLibrary(items) : filters(items) + cardGrid(filtered)
  }
  return `<div class="page-heading"><h1>${page === 'feedback' ? '同步给我的事项' : labels[page]}</h1><span>${project.name} · ${live ? '中央服' : '样例数据'}</span></div>
    ${page === 'designs' ? designInboxLink() : ''}${content}`
}

function showDialog(title, body, type = '', actions = '') {
  document.body.append(document.querySelector('#toast'))
  overlay.className = type
  overlay.setAttribute('aria-label', title)
  overlay.innerHTML = `<div class="dialog-head"><b>${title}</b>${actions}
    <button class="square" data-action="close" aria-label="关闭">${icon('close', 20)}</button></div>${body}`
  if (!overlay.open) overlay.showModal()
  overlay.scrollTop = 0
}

function readerTabs(item, original) {
  if (!item.source_format) return ''
  const format = {article: '分节文档', table: '表格', text: '纯文本', handoff: '交接记录'}[item.source_format]
  return `<nav class="reader-tabs" aria-label="阅读内容">
    ${item.snapshot ? `<a href="${detailLink(item)}&view=changes" ${showingChanges ? 'aria-current="page"' : ''}>变更脉络</a>` : ''}
    <a href="${detailLink(item)}" ${original || showingChanges ? '' : 'aria-current="page"'}>摘要</a>
    <a href="${detailLink(item, true)}" ${original ? 'aria-current="page"' : ''}>${icon('docs', 16)}查看原文${item.material_kinds?.length ? ` · ${item.material_kinds.length} 份材料` : ''}</a>
    <span>${format} · ${live ? '中央服' : '样例'}</span>
  </nav>`
}

function designDocuments(item) {
  if (!item.snapshot || !item.design_group) return documentSection(item)
  const current = byKind('designs').filter(row => !row.snapshot && row.design_group === item.design_group)
  const sections = [documentSection(item), ...current.map(documentSection)].join('')
  if (sections) return sections
  const related = byKind('designs').find(row => row.id === item.related_plan_id)
  if (related) {
    return `<p>此版本没有历史引用。以下方案与该记录有相同别名，可供对照。</p>
      <a class="handbook-link" href="${detailLink(related)}">${related.title} ${icon('right', 14)}</a>`
  }
  return current.length ? '<p>可从上方的方案页签查看当前文档。</p>' : '<p>此版本暂未关联可见文档。</p>'
}

function documentSection(item) {
  if (!item.documents?.length) return ''
  const heading = item.snapshot ? '演进记录中的历史引用' : '当前方案的关联文档'
  return `<section class="design-documents"><h3>${heading} · ${item.documents.length}</h3>
    ${item.documents.map(doc => `<details>
      <summary>${doc.title}${doc.filename ? ` · ${doc.filename}` : ''}</summary>
      ${doc.text ? `<p>${doc.text}</p>` : ''}
      ${doc.id ? `<a class="handbook-link" href="${detailLink(item)}&document=${doc.id}">${item.snapshot ? '读取引用版本' : '查看原文'} ${icon('right', 14)}</a>`
        : `<p>${item.snapshot ? '这份引用缺少版本信息，无法核对原文。' : '当前仅提供摘要。'}</p>`}
    </details>`).join('')}
    ${item.documents_truncated ? '<p>中央服仅返回了部分关联文档。</p>' : ''}</section>`
}

function designEditions(item) {
  if (!item.design_group) return ''
  const siblings = byKind('designs').filter(row => row.design_group === item.design_group)
  if (siblings.length < 2) return ''
  return `<nav class="design-editions" aria-label="同一主题的演进与方案">${siblings
    .sort((left, right) => Number(right.snapshot) - Number(left.snapshot))
    .map(row => `<a href="${detailLink(row)}${row.snapshot ? '&view=changes' : ''}" ${row.id === item.id ? 'aria-current="page"' : ''}>
      ${icon(row.snapshot ? 'designs' : 'docs', 15)}${row.snapshot ? '演进记录' : row.filename || row.title}
    </a>`).join('')}</nav>`
}

function isAgentActionableHandoff(item) {
  if (!item || item.kind !== 'feedback') return false
  return (item.collaboration_mode || 'handoff') !== 'notify'
}

function preferredCliAgent() {
  const saved = localStorage.getItem('sc-web:cli-agent') || 'codex'
  return ['codex', 'antigravity', 'claude-code', 'codemaker'].includes(saved) ? saved : 'codex'
}

function curationBar(item) {
  if (!live) return ''
  if (item.kind === 'feedback') {
    const st = item.recipient_status || 'pending'
    const actionable = isAgentActionableHandoff(item)
    const selectedAgent = preferredCliAgent()
    return `<div class="curation-bar">
      <span class="curation-label">跟进状态：${inboxStatusBadge(item)}</span>
      <button class="pill-btn ${st === 'acknowledged' ? 'active' : ''}" data-action="inbox-ack">✓ 确认接收</button>
      <button class="pill-btn ${st === 'resolved' ? 'active' : ''}" data-action="inbox-resolve">✔ 标记已解决</button>
      ${actionable ? `<button class="pill-btn" data-action="copy-codex">复制 Codex 启动指令</button>
      <span class="cli-launch-group">
        <select class="cli-agent-select" id="cliAgentSelect" aria-label="选择启动的 Agent">
          <option value="codex" ${selectedAgent === 'codex' ? 'selected' : ''}>Codex</option>
          <option value="antigravity" ${selectedAgent === 'antigravity' ? 'selected' : ''}>Antigravity</option>
          <option value="claude-code" ${selectedAgent === 'claude-code' ? 'selected' : ''}>Claude Code</option>
          <option value="codemaker" ${selectedAgent === 'codemaker' ? 'selected' : ''}>CodeMaker</option>
        </select>
        <button class="pill-btn accent" data-action="launch-cli">▶ 一键启动 CLI</button>
      </span>` : ''}
    </div>`
  }
  if (item.kind === 'methods' && item.is_owner) {
    return `<div class="curation-bar">
      <span class="curation-label">本人卡片治理：</span>
      ${item.inferred ? '<button class="pill-btn accent" data-action="method-confirm">✓ 确认正式卡片</button>' : '<span class="inbox-status status-resolved">已本人确认</span>'}
      <button class="pill-btn danger" data-action="method-revoke">撤回团队共享</button>
    </div>`
  }
  if ((item.kind === 'docs' || item.kind === 'designs') && item.resource_id) {
    const fb = item.feedback || {}
    const v = fb.viewer_vote || ''
    return `<div class="curation-bar">
      <button class="pill-btn ${v === 'helpful' ? 'active' : ''}" data-action="vote" data-vote="helpful">👍 有用 <b>${fb.helpful || 0}</b></button>
      <button class="pill-btn ${v === 'outdated' ? 'active' : ''}" data-action="vote" data-vote="outdated">⚠️ 过时 <b>${fb.outdated || 0}</b></button>
      <button class="pill-btn ${v === 'inaccurate' ? 'active' : ''}" data-action="vote" data-vote="inaccurate">👎 不准确 <b>${fb.inaccurate || 0}</b></button>
      ${item.can_curate ? `<span class="curation-sep"></span>
        <button class="pill-btn ${fb.archived ? 'active' : ''}" data-action="toggle-archive">${fb.archived ? '恢复展示' : '归档'}</button>
        <button class="pill-btn" data-action="edit-summary">编辑摘要</button>` : ''}
    </div>`
  }
  return ''
}

function detail(item, original) {
  const saved = bookmarks.has(item.id)
  const person = senderOf(item)
  const module = group(item.group)
  let body, related
  if (item.kind === 'feedback') {
    const type = intentTypes[item.intent_type]
    body = `${badge(item)}<h1>${item.title}</h1>
      <div class="meta">${avatar(person, 25)}${person.title} 同步给我 · ${module?.name || project.name} · ${item.date}</div>
      ${live ? curationBar(item) : (isAgentActionableHandoff(item) ? '<div class="curation-bar"><button class="pill-btn accent" data-action="copy-codex">复制 Codex 启动指令</button></div>' : '')}
      ${readerTabs(item, original)}
      <section class="next-action"><h3>需要我跟进</h3><p>${item.next_action}</p></section>`
    body += original ? '<div id="source" aria-live="polite">正在读取原文…</div>'
      : live ? '<p>打开原文查看交接详情和获授权的材料。</p>' : `<h3>${type.problem}</h3><p>${item.text}</p><h3>${type.goal}</h3><p>${item.goal}</p>`
    related = byKind('designs').filter(record => record.id === item.design)
  } else if (item.kind === 'members') {
    body = `<div class="person-title">${avatar(item, 58)}<div><h1>${item.title}</h1>${item.role}</div></div><p>${item.text}</p>`
    related = project.items.filter(record => record.owner === item.id)
    body += `<a class="handbook-link" href="${pageLink('methods', 'owner=' + item.id)}">${icon('methods')}查看个人蒸馏 · ${related.filter(record => record.kind === 'methods').length} 张卡片 ${icon('right', 15)}</a>`
  } else if (item.kind === 'methods') {
    const info = typeInfo(item)
    body = `${badge(item)}<h1>${item.title}</h1>
      <div class="meta"><a href="${detailLink(person)}">${avatar(person, 25)}${person.title}</a> · ${item.context} · ${item.date}</div>
      ${curationBar(item)}
      <p class="provenance ${item.inferred ? 'inferred' : ''}">${item.inferred ? '系统推断，使用前建议向本人确认。' : '本人确认'}</p>
      <h3>${info.prompt}</h3><p>${item.text}</p>
      ${item.advice ? `<h3>${live ? '个人经验' : info.action}</h3><p>${item.advice}</p>` : ''}
      ${item.boundary ? `<h3>适用边界</h3><p>${item.boundary}</p>` : ''}
      <a class="handbook-link" href="${pageLink('methods', 'owner=' + person.id)}">${icon('methods')}查看${person.title}的个人蒸馏 ${icon('right', 15)}</a>`
    related = byKind('methods').filter(record => record.owner === person.id && record.id !== item.id)
  } else {
    body = `${badge(item)}${item.feedback?.archived ? '<span class="inbox-status status-archived">已归档</span>' : ''}<h1>${item.title}</h1>
      <div class="meta"><a href="${detailLink(person)}">${avatar(person, 25)}${person.title}</a> · ${item.context || module.name} · ${item.date}</div>
      ${curationBar(item)}`
    body += designEditions(item)
    if (currentDocument) {
      body += `<a class="handbook-link" href="${detailLink(item)}">返回方案摘要</a>
        <h3>${currentDocument.title}${currentDocument.filename ? ` · ${currentDocument.filename}` : ''}</h3>`
    } else body += readerTabs(item, original)
    if (original || currentDocument || showingChanges) {
      body += '<div id="source" aria-live="polite">正在读取原文…</div>'
      if (showingChanges) body += designDocuments(item)
    } else if (live) {
      body += `<h3>${item.status || '内容摘要'}</h3><p>${item.text || '暂无摘要'}</p>`
      body += designDocuments(item)
      if (item.blocker) body += `<h3>报告的阻塞</h3><p>${item.blocker}</p>`
    } else if (item.kind === 'work') {
      const summary = {
        已完成: '验收已通过，已计入模块完成进度。', 待验证: '实现已提交，等待验收结果。',
        进行中: `正在推进「${module.name}」的本期联调。`, 待开始: '已排入当前里程碑，尚未开始。',
      }
      body += `<h3>${item.status === '已阻塞' ? '阻塞原因与下一步' : '当前进展'}</h3><p>${item.text || summary[item.status]}</p>`
    } else if (item.kind === 'designs') {
      body += `<h3>当前方案</h3><p>${item.text}</p><h3>调整原因</h3><p>${item.extra}</p>`
    } else {
      if (item.extra) body += `<p class="notice">${item.extra === '离线' ? '原文来源离线，当前可查看授权摘要。' : '当前仅提供摘要。'}</p>`
      body += `<p>${item.text}</p>`
    }
    related = live ? [] : groupItems(item.group).filter(record => record.id !== item.id)
  }
  const connections = kinds.map(kind => {
    const matches = related.filter(record => record.kind === kind)
    if (!matches.length) return ''
    return `<details open><summary>${counts[kind]} · ${matches.length}</summary><div class="related-grid">${matches.map(row =>
      `<a class="related" href="${detailLink(row)}">${icon(kind, 16)}<span>${row.title}</span>${icon('right', 14)}</a>`).join('')}</div></details>`
  }).join('')
  const relatedTitle = item.kind === 'feedback' ? '关联设计' : item.kind === 'methods' ? '该成员的其他卡片' : person ? '同模块内容' : '负责与参与'
  return `<div class="reader">
    <div class="reader-tools">
      <a href="${pageLink(page, params.toString())}">${icon('right', 16)}返回${labels[page]}</a>
      <button class="${saved ? 'marked' : ''}" data-action="save">${icon('saved', 17, saved)}${saved ? '取消收藏' : '收藏'}</button>
      <button data-action="copy">${icon('link', 17)}复制链接</button>
    </div>
    <article class="card">${body}</article>
    ${connections ? `<section class="card connections"><h2>${relatedTitle}</h2>${connections}</section>` : ''}
  </div>`
}

function materialCard(material) {
  const card = document.createElement('figure')
  const title = document.createElement('figcaption')
  title.textContent = `${materialLabels[material.kind]} · ${material.title}`
  card.append(title)
  let url
  try {
    url = new URL(material.url, location.origin)
    if (url.username || url.password || !['https:', 'http:'].includes(url.protocol)
      || (url.origin !== location.origin && url.protocol !== 'https:')) throw Error()
  } catch {
    card.append('材料地址不可用')
    return card
  }
  const link = document.createElement('a')
  link.href = url.href
  link.target = '_blank'
  link.rel = 'noopener noreferrer'
  link.textContent = `打开${materialLabels[material.kind]} ↗`
  if (url.origin === location.origin && material.kind === 'image') {
    const zoom = document.createElement('button')
    zoom.setAttribute('aria-label', '放大图片')
    const image = new Image()
    image.alt = material.title
    image.src = url.href
    zoom.append(image)
    zoom.onclick = () => {
      showDialog('查看原图', '', 'image-dialog')
      overlay.append(image.cloneNode())
    }
    card.append(zoom)
  } else if (url.origin === location.origin && material.kind === 'video') {
    const video = document.createElement('video')
    video.controls = true
    video.playsInline = true
    video.preload = 'metadata'
    video.setAttribute('aria-label', material.title)
    video.src = url.href
    video.onerror = () => video.replaceWith('当前浏览器无法播放，请打开原视频。')
    card.append(video)
  }
  card.append(link)
  return card
}

function renderChanges(output, source, append) {
  const sections = source.outline || []
  const history = source.content.split(/^##\s+演进过程[ \t]*\r?$/m)[1]?.trim()
  if (!sections.length) {
    append(output, 'p', '此版本尚未按主题整理，以下保留原文中的段落顺序。').className = 'notice'
    append(output, 'pre', history || source.content)
    return
  }
  const paragraphs = history?.split(/\n\s*\n/) || []
  const nav = append(output, 'nav')
  nav.className = 'change-topics'
  nav.setAttribute('aria-label', '按职责查看变更')
  const panel = append(output, 'section')
  panel.className = 'change-list'
  function select(section, button) {
    for (const tab of nav.children) tab.setAttribute('aria-pressed', String(tab === button))
    panel.replaceChildren()
    const origin = section.changes.some(entry => entry.paragraphs.length) ? '按本版原文人工整理，可展开核对依据。' : ''
    append(panel, 'p', `${origin}箭头表示方案变化，各项之间不表示时间先后。`).className = 'change-note'
    for (const entry of section.changes) {
      const block = append(panel, 'section')
      append(block, 'h3', entry.title)
      append(block, 'p', entry.change).className = 'change-decision'
      append(block, 'p', entry.reason)
      if (!entry.paragraphs.length) continue
      const evidence = append(block, 'details')
      append(evidence, 'summary', `查看依据 · 演进过程第 ${entry.paragraphs.join('、')} 段`)
      for (const number of entry.paragraphs) append(evidence, 'p', paragraphs[number - 1])
    }
  }
  for (const section of sections) {
    const button = append(nav, 'button', section.title)
    append(button, 'span', String(section.changes.length))
    button.onclick = () => select(section, button)
  }
  select(sections[0], nav.firstElementChild)
}

async function readOriginal(item) {
  const target = shell.querySelector('#source')
  if (!target) return
  originalRequest?.abort()
  const request = new AbortController()
  originalRequest = request
  const timeout = setTimeout(() => request.abort(), 10000)
  try {
    const operation = live && item.kind === 'feedback' ? 'handoff' : 'source'
    const response = await fetch(`${api}/${operation}/${project.id}/${currentDocument?.id || item.id}`, { signal: request.signal })
    if (live && response.status === 401) return endSession()
    if (!response.ok) {
      if (live) {
        target.innerHTML = '<p class="notice"></p><button data-action="retry">重新读取</button>'
        target.querySelector('p').textContent = (await response.json()).error
        return
      }
      throw Error('Source unavailable')
    }
    const source = await response.json()
    if (source.format !== item.source_format) throw Error('Unexpected source format')
    const output = document.createDocumentFragment()
    const append = (parent, tag, value = '') => {
      const node = document.createElement(tag)
      node.textContent = value
      parent.append(node)
      return node
    }
    if (showingChanges) {
      renderChanges(output, source, append)
    } else if (source.format === 'article' || source.format === 'handoff') {
      if (source.materials?.length) {
        const gallery = append(output, 'div')
        gallery.className = 'materials'
        for (const material of source.materials) gallery.append(materialCard(material))
      }
      for (const [heading, content] of source.sections) {
        append(output, 'h2', heading)
        append(output, 'p', content)
      }
    } else if (source.format === 'table') {
      const table = append(output, 'table')
      const header = append(append(table, 'thead'), 'tr')
      for (const column of source.columns) append(header, 'th', column)
      const rows = append(table, 'tbody')
      for (const values of source.rows) {
        const row = append(rows, 'tr')
        for (const value of values) append(row, 'td', value)
      }
    } else if (source.format === 'text') {
      append(output, 'pre', source.content)
    } else throw Error('Unsupported source format')
    target.replaceChildren(output)
  } catch {
    if (target.isConnected && request === originalRequest) {
      target.innerHTML = '<p class="notice">原文暂时无法读取。可以返回摘要或稍后重试。</p><button data-action="retry">重新读取</button>'
    }
  } finally {
    clearTimeout(timeout)
  }
}

function showSearch() {
  showDialog(`搜索 · ${project.name}`, `<div class="search-input">${icon('search')}
    <input type="search" placeholder="输入工作项、设计、知识或成员…" aria-label="搜索关键词" autocomplete="off" autofocus></div>
    <div id="matches"></div>`, 'search-dialog')
  const input = overlay.querySelector('input')
  const results = overlay.querySelector('#matches')
  if (live) {
    const submit = document.createElement('button')
    submit.className = 'central-query'
    submit.textContent = '中央搜索'
    submit.onclick = () => {
      const target = new URL(location.href)
      target.search = ''
      if (input.value.trim()) target.searchParams.set('q', input.value.trim().slice(0, 160))
      target.hash = pageLink(kinds.includes(page) ? page : 'home')
      location.assign(target)
    }
    input.after(submit)
  }
  const update = () => {
    const keyword = input.value.trim().toLowerCase()
    const matches = keyword ? records().filter(item =>
      [item.title, item.role, item.text, item.extra, item.status, group(item.group)?.name, member(item.owner)?.title,
        libraries[item.kind] ? typeInfo(item).label : '', item.context, item.advice, item.boundary,
        feedbackFilters[item.intent_type], item.goal, item.next_action]
        .join(' ').toLowerCase().includes(keyword)) : recent().slice(0, 5)
    results.innerHTML = `<h3>${keyword ? `${matches.length} 个结果` : '最近更新'}</h3>` +
      (matches.map(itemRow).join('') || empty('当前项目没有匹配内容'))
  }
  input.addEventListener('input', update)
  input.addEventListener('keydown', event => {
    if (event.key === 'Enter' && !event.isComposing) {
      if (live) overlay.querySelector('.central-query').click()
      else results.querySelector('a')?.click()
    }
  })
  input.focus()
  update()
}

function render() {
  originalRequest?.abort()
  if (lastView && !currentItem) positions.set(lastView, window.scrollY)
  delete overlay.dataset.refreshInbox
  overlay.close()
  const [route, query] = location.hash.slice(1).split('?')
  const [key, target] = route.split('/')
  if (live && key && key !== liveProject.id) return location.reload()
  project = live ? liveProject : projects.find(entry => entry.id === key) || projects[0]
  page = Object.hasOwn(labels, target) ? target : 'home'
  params = new URLSearchParams(query)
  if (!group(params.get('group'))) params.delete('group')
  if (!libraries[page] || !Object.hasOwn(libraries[page], params.get('type'))) params.delete('type')
  if (page !== 'methods' || !member(params.get('owner'))) params.delete('owner')
  if (page !== 'work' || !statuses.includes(params.get('status'))) params.delete('status')
  if (params.get('filter') === 'optimization') params.set('filter', 'experience_optimization')
  if (params.get('filter') === 'feedback') params.set('filter', 'bug_diagnosis')
  if (page !== 'feedback' || !Object.hasOwn(feedbackFilters, params.get('filter'))) params.delete('filter')
  if (!/^[1-9]\d{0,6}$/.test(params.get('p'))) params.delete('p')
  const item = records().find(entry => entry.id === params.get('item'))
  const original = item?.source_format && params.get('view') === 'source'
  const documentId = params.get('document')
  currentDocument = item?.documents?.find(doc => doc.id && doc.id === documentId)
  showingChanges = Boolean(item?.snapshot && !currentDocument && params.get('view') === 'changes')
  params.delete('item')
  params.delete('view')
  params.delete('document')
  currentItem = item
  if (item?.kind === 'feedback') markRead([item])
  try {
    bookmarks = new Set(JSON.parse(localStorage.getItem(savedKey()) || '[]'))
  } catch {
    bookmarks = new Set()
  }
  document.title = `${item?.title || labels[page]} · ${project.name} · Shared Context`
  document.body.classList.remove('nav-open')
  let content = item ? detail(item, original) : page === 'home' ? overview() : listing()
  if (live && !item) {
    const warnings = project.warnings.filter(message =>
      page === 'home' || (page === 'methods' && message.includes('成员')) ||
      (page === 'work' && /任务|进度/.test(message)) ||
      (['docs', 'designs'].includes(page) && /资料|工作区/.test(message)) ||
      (page === 'docs' && message.includes('项目知识')) ||
      (page === 'designs' && message.includes('设计演进')))
    if (warnings.length) content = `<div class="central-warning">${warnings.join(' · ')}</div>` + content
    if (currentQuery) content = `<div class="central-warning">中央搜索「${escapeText(currentQuery)}」 <a href="/${pageLink(page)}">清除搜索</a></div>` + content
  }
  shell.innerHTML = frame(content)
  const selectedPerson = shell.querySelector('.handbook nav [aria-current]')
  if (selectedPerson) {
    const strip = selectedPerson.parentElement
    strip.scrollLeft = selectedPerson.getBoundingClientRect().left - strip.getBoundingClientRect().left
      - (strip.clientWidth - selectedPerson.offsetWidth) / 2
  }
  const view = pageLink(page, params.toString())
  window.scrollTo(0, item ? 0 : positions.get(view) || 0)
  lastView = view
  if (original || currentDocument || showingChanges) readOriginal(item)
  if (live && page === 'changes' && !item && (!changesData || changesProjectId !== project.id) && !changesLoading) {
    loadChangedFiles()
  }
}

function closeDialog() {
  overlay.close()
  if (overlay.dataset.refreshInbox) {
    delete overlay.dataset.refreshInbox
    refreshIndicators()
  }
}

async function copyLink() {
  try {
    await navigator.clipboard.writeText(location.href)
    notify('链接已复制')
  } catch {
    const input = document.createElement('input')
    input.value = location.href
    input.readOnly = true
    input.className = 'copy-field'
    shell.querySelector('.copy-field')?.remove()
    shell.querySelector('article').prepend(input)
    input.select()
    if (document.execCommand('copy')) {
      input.remove()
      notify('链接已复制')
    } else notify('请按 Ctrl+C 复制已选链接')
  }
}

function saveItem() {
  const id = currentItem.id
  if (bookmarks.has(id)) bookmarks.delete(id)
  else bookmarks.add(id)
  try {
    localStorage.setItem(savedKey(), JSON.stringify([...bookmarks]))
    const saved = bookmarks.has(id)
    const button = shell.querySelector('[data-action=save]')
    button.classList.toggle('marked', saved)
    button.innerHTML = icon('saved', 17, saved) + (saved ? '取消收藏' : '收藏')
    notify(saved ? '已收藏到当前浏览器' : '已取消收藏')
  } catch {
    if (bookmarks.has(id)) bookmarks.delete(id)
    else bookmarks.add(id)
    notify('浏览器存储不可用，收藏未保存')
  }
}

function notifications() {
  const links = pending().slice(0, 3).map(item => `
    <a class="inbox-preview" href="${pageLink('feedback', 'item=' + item.id)}"><i class="unread-dot"></i>
      <span>${item.title}<small>${senderOf(item).title} · ${item.date.slice(5)}</small></span>${icon('right', 15)}</a>`).join('')
  showDialog('通知', `<div class="popup-feed">
    <a class="inbox-link" href="${pageLink('feedback')}">同步给我的事项 ${unreadCount()}${icon('right', 15)}</a>
    ${links}<h3>最近动态</h3>${activity(recent().slice(0, 3))}<a href="${pageLink('activity')}">查看全部动态</a></div>`)
}

async function copyText(text, successMessage = '已复制到剪贴板') {
  try {
    await navigator.clipboard.writeText(text)
    notify(successMessage)
  } catch {
    const area = document.createElement('textarea')
    area.value = text
    area.className = 'copy-field'
    shell.querySelector('.copy-field')?.remove()
    ;(overlay.open ? overlay : shell.querySelector('article') || shell).prepend(area)
    area.select()
    if (document.execCommand('copy')) {
      area.remove()
      notify(successMessage)
    } else notify('请按 Ctrl+C 复制已选内容')
  }
}

async function copyCodexPrompt() {
  if (!currentItem) return
  const unescape = s => {
    const el = document.createElement('textarea')
    el.innerHTML = s || ''
    return el.value
  }
  const title = unescape(currentItem.title)
  const nextAction = unescape(currentItem.next_action || currentItem.text)
  const prompt = [
    `请帮我处理同事同步过来的工作交接（项目：${unescape(project.name)}）：`,
    `- 交接标题：${title}`,
    `- 交接 ID：${currentItem.id}`,
    `- 需要跟进：${nextAction}`,
    `请先调用 inbox_work_intents(action="read", handoff_id="${currentItem.id}") 读取完整上下文与证据材料，再结合项目规则和设计演进给出执行方案。`,
  ].join('\n')
  await copyText(prompt, '已复制 Codex 启动指令')
}

async function updateInboxStatus(status) {
  if (!live || !currentItem) return
  const res = await sessionRequest('inbox/ack', { handoff_id: currentItem.id, status })
  if (res.status === 401) return endSession()
  const body = await res.json().catch(() => ({}))
  if (!res.ok) return notify(body.error || '更新状态失败')
  currentItem.recipient_status = status
  render()
  notify(status === 'resolved' ? '已标记为已解决' : '已确认接收')
}

async function launchCliFromWeb(button) {
  if (!live || !currentItem || !isAgentActionableHandoff(currentItem)) return
  const select = document.getElementById('cliAgentSelect')
  const agent = select ? select.value : preferredCliAgent()
  localStorage.setItem('sc-web:cli-agent', agent)
  const agentLabels = { codex: 'Codex', antigravity: 'Antigravity', 'claude-code': 'Claude Code', codemaker: 'CodeMaker' }
  const label = agentLabels[agent] || agent
  const prevText = button?.textContent || '▶ 一键启动 CLI'
  if (button) {
    button.disabled = true
    button.textContent = '启动中…'
  }
  try {
    const res = await sessionRequest('inbox/launch-cli', {
      handoff_id: currentItem.id,
      agent,
      auto_reply: false,
    })
    if (res.status === 401) return endSession()
    const body = await res.json().catch(() => ({}))
    if (!res.ok) {
      return notify(body.error || `启动 ${label} 失败`)
    }
    if (currentItem.recipient_status !== 'resolved') {
      currentItem.recipient_status = 'acknowledged'
      render()
    }
    if (body.status === 'fallback_clipboard') {
      notify(`已复制指令并唤起本机 ${label} 桌面端`)
    } else {
      notify(`已在本机终端启动 ${label} CLI`)
    }
  } finally {
    if (button && button.isConnected) {
      button.disabled = false
      button.textContent = prevText
    }
  }
}

async function submitVote(vote) {
  if (!live || !currentItem) return
  const current = currentItem.feedback?.viewer_vote || ''
  const nextVote = current === vote ? '' : vote
  const res = await sessionRequest('feedback', {
    project_id: project.id,
    item_id: currentItem.id,
    resource_id: currentItem.resource_id || '',
    vote: nextVote,
  })
  if (res.status === 401) return endSession()
  const body = await res.json().catch(() => ({}))
  if (!res.ok) return notify(body.error || '反馈提交失败')
  currentItem.feedback = body.signals || currentItem.feedback
  render()
  notify(nextVote ? '已记录质量反馈（将影响混合搜索排序）' : '已取消反馈')
}

async function toggleArchive() {
  if (!live || !currentItem) return
  const archived = Boolean(currentItem.feedback?.archived)
  const res = await sessionRequest('design/action', {
    project_id: project.id,
    item_id: currentItem.id,
    resource_id: currentItem.resource_id || '',
    action: archived ? 'unarchive' : 'archive',
  })
  if (res.status === 401) return endSession()
  const body = await res.json().catch(() => ({}))
  if (!res.ok) return notify(body.error || '操作无权限或失败')
  currentItem.feedback = body.signals || currentItem.feedback
  render()
  notify(archived ? '已恢复展示' : '已归档（搜索将自动降权）')
}

async function editSummary() {
  if (!live || !currentItem) return
  const next = window.prompt('输入新的展示摘要（留空则恢复原始摘要）：', currentItem.text || '')
  if (next === null) return
  const res = await sessionRequest('design/action', {
    project_id: project.id,
    item_id: currentItem.id,
    resource_id: currentItem.resource_id || '',
    action: 'edit_summary',
    summary: next,
  })
  if (res.status === 401) return endSession()
  const body = await res.json().catch(() => ({}))
  if (!res.ok) return notify(body.error || '摘要更新失败')
  currentItem.text = escapeText(next.trim() || currentItem.text)
  currentItem.feedback = body.signals || currentItem.feedback
  render()
  notify('摘要已更新')
}

async function runMethodAction(action) {
  if (!live || !currentItem) return
  if (action === 'revoke' && !window.confirm('确认撤回此卡片的团队共享吗？撤回后同事将无法检索到它。')) return
  const res = await sessionRequest('methods/action', {
    project_id: project.id,
    item_id: currentItem.id,
    canonical_resource_id: currentItem.canonical_resource_id || '',
    action,
  })
  if (res.status === 401) return endSession()
  const body = await res.json().catch(() => ({}))
  if (!res.ok) return notify(body.error || '卡片治理操作失败')
  if (action === 'confirm') {
    currentItem.inferred = false
    currentItem.confirmation_state = 'owner_confirmed'
    render()
    notify('已确认为本人正式方法卡片')
  } else {
    notify('已撤回团队共享，正在刷新项目数据…')
    location.hash = pageLink('methods')
    await refreshProject(true)
  }
}

async function showBrief() {
  showDialog(`模块接手简报 · ${project.name}`, `<div class="brief-panel">
    <div class="search-input">${icon('docs')}<input id="brief-topic" type="search" placeholder="输入模块名或主题关键词（留空生成全项目简报）…">
      <button class="central-query" id="brief-run">生成简报</button></div>
    <div id="brief-body"><p class="notice">正在聚合规则、设计演进、阻塞项与同事共享方法…</p></div>
  </div>`, 'search-dialog')
  const input = overlay.querySelector('#brief-topic')
  const body = overlay.querySelector('#brief-body')
  const run = async () => {
    const topic = input.value.trim()
    body.innerHTML = '<p class="notice">正在生成…</p>'
    try {
      let markdown = ''
      if (live) {
        const res = await fetch(`${api}/brief?project=${encodeURIComponent(project.id)}&module=${encodeURIComponent(topic)}`, {cache: 'no-store'})
        if (res.status === 401) return endSession()
        if (!res.ok) throw Error('brief_failed')
        const data = await res.json()
        markdown = data.brief_markdown || ''
      } else {
        const kw = topic.toLowerCase()
        const match = item => !kw || [item.title, item.text, item.context].join(' ').toLowerCase().includes(kw)
        const lines = [`# 模块接手简报：${project.name}${topic ? ' · ' + topic : ''}`, '']
        for (const [k, label] of [['docs', '核心规则'], ['designs', '设计演进'], ['work', '工作与阻塞'], ['methods', '同事方法']]) {
          lines.push(`## ${label}`)
          const hits = byKind(k).filter(match).slice(0, 5)
          lines.push(...(hits.length ? hits.map(r => `- **${r.title}** — ${r.text || ''}`) : ['- （暂无匹配）']), '')
        }
        markdown = lines.join('\n')
      }
      body.replaceChildren()
      const bar = document.createElement('div')
      bar.className = 'curation-bar'
      const copyBtn = document.createElement('button')
      copyBtn.className = 'pill-btn accent'
      copyBtn.textContent = '复制简报给 Agent'
      copyBtn.onclick = () => copyText(markdown, '已复制模块接手简报')
      bar.append(copyBtn)
      const pre = document.createElement('pre')
      pre.className = 'brief-pre'
      pre.textContent = markdown
      body.append(bar, pre)
    } catch {
      body.innerHTML = '<p class="notice">暂时无法生成简报，请稍后重试。</p>'
    }
  }
  overlay.querySelector('#brief-run').onclick = run
  input.addEventListener('keydown', e => { if (e.key === 'Enter') run() })
  run()
}

async function showDiagnostics() {
  if (!live) return
  showDialog('系统诊断与成本面板', '<div class="diag-panel"><p class="notice">正在获取中央服诊断与遥测数据…</p></div>', 'search-dialog')
  const panel = overlay.querySelector('.diag-panel')
  try {
    const res = await fetch(`${api}/diagnostics`, {cache: 'no-store'})
    if (res.status === 401) return endSession()
    if (!res.ok) throw Error('diag_failed')
    const d = await res.json()
    const llm = d.llm_usage || {}
    const flags = d.optimization_flags || {}
    const fb = d.feedback_stats || {}
    const count = value => Number(value || 0).toLocaleString('zh-CN')
    const hitRate = row => row.prompt_tokens ? `${(100 * row.prompt_cache_hit_tokens / row.prompt_tokens).toFixed(1)}%` : '—'
    const usageTable = (title, entries) => !entries.length ? '' : `
      <details class="diag-usage" open><summary>${title}</summary><div><table>
        <thead><tr><th>来源</th><th>调用</th><th>失败</th><th>命中</th><th>未命中</th><th>输出</th><th>命中率</th></tr></thead>
        <tbody>${entries.map(([name, row]) => `<tr><td>${escapeText(name)}</td><td>${count(row.calls)}</td>
          <td>${count(row.error_calls)}</td><td>${count(row.prompt_cache_hit_tokens)}</td>
          <td>${count(row.prompt_cache_miss_tokens)}</td><td>${count(row.completion_tokens)}</td><td>${hitRate(row)}</td></tr>`).join('')}</tbody>
      </table></div></details>`
    const taskNames = {
      central_classify_resources_batch: '资料批量分类', central_classify_resource: '资料分类',
      central_user_knowledge: '个人卡片审核', central_design_canonical: '设计合并',
      central_design_canonical_patch: '设计增量合并', central_search_rerank: '搜索重排',
      central_design_search: '设计搜索', admit_persistent_design_objects: '设计准入',
      maintain_bound_design_notes: '设计笔记', batch_classify_and_group_agent_modified_design_artifacts: '设计文档分类',
      triage_design_history_windows: '设计预筛', 'triage_multi_route_history_windows.v1': '联合预筛',
      'triage_owner_work_knowledge_history.v1': '个人预筛', 'user_knowledge_deep_extraction.v1': '个人深度抽取',
      'user_work_knowledge_admission_batch.v1': '个人准入',
    }
    const tasks = (llm.tasks || []).map(row => [
      `${row.side === 'central' ? '中央' : '本机'} · ${taskNames[row.task] || row.task} · ${row.model}`, row,
    ])
    const hours = Object.entries(llm.hours || {}).map(([hour, row]) => [`${hour.slice(11, 13)} 时`, row])
    panel.innerHTML = `
      <div class="diag-grid">
        <div class="diag-card"><span>活跃项目</span><strong>${d.broker?.active_projects ?? 0}</strong></div>
        <div class="diag-card"><span>今日模型调用</span><strong>${count(llm.calls)}</strong></div>
        <div class="diag-card"><span>已计量 Tokens</span><strong>${count(llm.total_tokens)}</strong></div>
        <div class="diag-card"><span>输入缓存命中率</span><strong>${hitRate(llm)}</strong></div>
      </div>
      <p>${escapeText(llm.since || '')} · ${llm.include_plugin ? '中央服和本机插件' : '中央服'} · 按服务端时间统计，保留 30 天。其他电脑的插件用量不在此表内。</p>
      ${llm.status === 'unavailable' ? '<p class="notice">用量账本暂不可读，请稍后重试。</p>' : ''}
      ${llm.status === 'empty' ? '<p>今日尚无新记录。升级前的调用未计入。</p>' : ''}
      ${llm.unknown_usage_calls ? `<p class="notice">${count(llm.unknown_usage_calls)} 次调用未返回 Token 用量，实际费用请核对服务商账单。</p>` : ''}
      ${usageTable('按小时查看', hours)}
      ${usageTable('按任务和模型查看', tasks)}
      <h3>质量反馈闭环统计</h3>
      <p>总反馈 ${fb.votes ?? 0} 条（有用 ${fb.helpful ?? 0} · 过时 ${fb.outdated ?? 0} · 不准确 ${fb.inaccurate ?? 0} · 已归档 ${fb.archived ?? 0}）</p>
      <h3>当前降本与检索策略</h3>
      <ul class="diag-flags">
        <li>混合检索（稀疏+概念语义 RRF）：<b>${flags.hybrid_search_enabled ? '已启用' : '关闭'}</b></li>
        <li>本地 Embedding 向量服务：<b>${flags.local_embedding_configured ? '已配置' : '零依赖内置语义模式'}</b></li>
        <li>在线搜索 LLM 重排模式：<b>${escapeText(String(flags.search_rerank_mode || 'auto'))}</b></li>
        <li>Artifact Steward 批处理：<b>${flags.artifact_steward_batching ? '已启用' : '关闭'}</b></li>
        <li>资料快速分类 <b>${flags.artifact_fast_path ? '已启用' : '关闭'}</b></li>
        <li>个人卡片独立审核 <b>${flags.user_zero_candidate_fast_path ? '部分跳过' : '已保留'}</b></li>
        <li>Design 增量 Patch 合并：<b>${flags.design_incremental_merge ? '已启用' : '默认全量'}</b></li>
      </ul>`
  } catch {
    panel.innerHTML = '<p class="notice">暂时无法获取诊断信息。</p>'
  }
}

function connect() {
  const actions = {
    logout: async () => {
      await sessionRequest('logout', {})
      localStorage.setItem('sc-live:logout', String(Date.now()))
      endSession()
    },
    close: closeDialog,
    search: showSearch,
    brief: showBrief,
    diagnostics: showDiagnostics,
    'inbox-ack': () => updateInboxStatus('acknowledged'),
    'inbox-resolve': () => updateInboxStatus('resolved'),
    'copy-codex': copyCodexPrompt,
    'launch-cli': btn => launchCliFromWeb(btn),
    'toggle-archive': toggleArchive,
    'edit-summary': editSummary,
    'method-confirm': () => runMethodAction('confirm'),
    'method-revoke': () => runMethodAction('revoke'),
    'refresh-project': () => refreshProject(true),
    save: saveItem,
    retry: () => readOriginal(currentItem),
    copy: copyLink,
    nav: () => document.body.classList.toggle(matchMedia('(max-width: 780px)').matches ? 'nav-open' : 'compact'),
    switch: () => showDialog('切换项目', `<div class="choices">${projects.map(entry => `
      <a href="#${entry.id}/home"><span class="thumbnail ${entry.id}"></span>${entry.name}${unreadCount(entry)}${entry === project ? icon('check') : ''}</a>`).join('')}</div>`),
    news: notifications,
    'refresh-inbox': loadInbox,
    'changes-refresh': () => loadChangedFiles(),
    'changes-add': showAddChangedFileDialog,
    'changes-user': btn => {
      changesFilter.user = btn.dataset.user || ''
      render()
    },
    'changes-overlap': () => {
      changesFilter.overlapOnly = !changesFilter.overlapOnly
      render()
    },
    'changes-noise': () => {
      changesFilter.showNoise = !changesFilter.showNoise
      render()
    },
    'changes-all-repos': () => {
      changesFilter.allRepos = !changesFilter.allRepos
      changesFilter.repo = ''
      loadChangedFiles()
    },
    'changes-remove': async btn => {
      const repoKey = btn.dataset.repo || ''
      const relPath = btn.dataset.path || ''
      if (!repoKey || !relPath) return
      btn.disabled = true
      await mutateChangedFile({ action: 'remove_file', repo_key: repoKey, rel_path: relPath }, '已移除该文件（不会自动重传）')
    },
    'changes-clear-repo': async btn => {
      const repoKey = btn.dataset.repo || ''
      const repoName = btn.dataset.name || repoKey
      if (!repoKey) return
      if (!confirm(`确定要清空你在「${repoName}」下登记的全部改动文件吗？`)) return
      btn.disabled = true
      await mutateChangedFile({ action: 'clear_repo', repo_key: repoKey }, `已清空你在 ${repoName} 的改动文件`)
    },
    'changes-restore': async btn => {
      const repoKey = btn.dataset.repo || ''
      const relPath = btn.dataset.path || ''
      if (!repoKey || !relPath) return
      btn.disabled = true
      await mutateChangedFile({ action: 'restore_suppressed', repo_key: repoKey, rel_path: relPath }, '已恢复追踪，本机下次同步生效')
    },
    'read-all': () => {
      markRead(pending())
      render()
      notify('当前项目的同步事项已全部标为已读')
    },
    help: () => showDialog('使用帮助', live ? `<article><h2>中央服 · 闭环治理工作空间</h2>
      <p>点击左侧项目名称切换项目。按 Ctrl K 筛选当前结果，按回车重新查询中央服。</p>
      <p>支持收件箱确认接收/标记已解决与一键复制给 Codex、知识/设计质量反馈（直接影响混合检索权重）、本人方法卡确认/撤回、模块接手简报及系统成本诊断。</p>
      <p>所有操作均由中央服按本人权限校验。离开共享设备前请退出登录。</p></article>` : `<article><h2>团队工作空间 · 只读演示</h2>
      <p>这里的项目、人员和记录均为虚构样例，数据截至 2026 年 12 月 18 日。点击左上角的项目名称可切换项目。</p>
      <p>进度按已验收的工作项占比计算。概览曲线展示 12 月 1 日至 18 日每天及前两天内更新的记录数，按每条记录最近一次更新计算。</p>
      <p>按 Ctrl K 搜索当前项目，按 Esc 关闭弹窗。在详情中可以复制链接，收藏保存在当前浏览器。</p></article>`),
  }
  document.addEventListener('click', event => {
    const btn = event.target.closest('[data-action]')
    const action = btn?.dataset.action
    if (action === 'vote') submitVote(btn.dataset.vote)
    else if (action && actions[action]) actions[action](btn)
    if (event.target === overlay) {
      const bounds = overlay.getBoundingClientRect()
      if (event.clientX < bounds.left || event.clientX > bounds.right || event.clientY < bounds.top || event.clientY > bounds.bottom) closeDialog()
    }
    const link = event.target.closest('a')
    if (link && link.hash === location.hash) render()
  })
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape') {
      if (!overlay.open && !document.body.classList.contains('nav-open') && currentItem) location.hash = lastView
      document.body.classList.remove('nav-open')
    }
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
      event.preventDefault()
      if (overlay.open) closeDialog()
      showSearch()
    }
  })
  overlay.addEventListener('cancel', event => {
    event.preventDefault()
    closeDialog()
  })
  shell.addEventListener('change', event => {
    if (event.target.id === 'changesRepoSelect') {
      changesFilter.repo = event.target.value || ''
      render()
      return
    }
    if (event.target.id !== 'group') return
    params.delete('p')
    if (event.target.value) params.set('group', event.target.value)
    else params.delete('group')
    location.hash = pageLink(page, params.toString())
  })
  shell.addEventListener('input', event => {
    if (event.target.id !== 'changesPathSearch') return
    changesFilter.query = event.target.value || ''
    const pos = event.target.selectionStart
    render()
    const nextInput = shell.querySelector('#changesPathSearch')
    if (nextInput) {
      nextInput.focus()
      if (typeof pos === 'number') nextInput.setSelectionRange(pos, pos)
    }
  })
  window.addEventListener('hashchange', render)
  window.addEventListener('storage', event => {
    if (live && event.key === 'sc-live:logout') return endSession()
    if (event.key === null) readReceipts.clear()
    else if (!event.key.startsWith(`${storageKey}:read:`)) return
    else if (event.newValue === '1') readReceipts.add(event.key)
    else readReceipts.delete(event.key)
    refreshIndicators()
  })
  const refreshInbox = () => {
    if (document.hidden) return
    loadInbox()
    if (live && !currentQuery && !currentItem && !overlay.open && ['designs', 'methods'].includes(page)
        && Date.now() - lastUpdated >= 55000) refreshProject()
  }
  document.addEventListener('visibilitychange', refreshInbox)
  setInterval(refreshInbox, 60000)
}

async function sessionRequest(action, payload) {
  return fetch(`${api}/${action}`, {method: 'POST', headers: {'X-Workspace-Request': '1', 'Content-Type': 'application/json'},
    body: JSON.stringify(payload)})
}

function endSession() {
  overlay.close()
  shell.replaceChildren()
  location.replace('/')
}

async function passwordRequest(action, payload) {
  if (document.documentElement.dataset.live !== 'trial') return sessionRequest(action, payload)
  const response = await sessionRequest('password-key', {})
  if (!response.ok) return response
  const {nonce, public_key: publicKey} = await response.json()
  const decode = text => Uint8Array.from(atob(text), char => char.charCodeAt(0))
  const encode = bytes => btoa(String.fromCharCode(...bytes))
  const pair = window.nacl.box.keyPair()
  const message = new TextEncoder().encode(JSON.stringify({...payload, path: `${api}/${action}`}))
  const ciphertext = window.nacl.box(message, decode(nonce), decode(publicKey), pair.secretKey)
  return sessionRequest(action, {nonce, public_key: encode(pair.publicKey), ciphertext: encode(ciphertext)})
}

function login(mode = 'login', verified = '') {
  const register = mode === 'register'
  const codeOnly = mode === 'code'
  const heading = register ? '首次注册' : codeOnly ? '验证成员身份' : '登录团队工作空间'
  const passwordMode = register ? 'new-password' : 'current-password'
  const trial = document.documentElement.dataset.live === 'trial'
  shell.innerHTML = `<main class="login"><section class="card">
    <div class="login-cover"><div class="brand"><img src="/mark.svg" alt="">Shared Context</div></div>
    <div class="login-content">
    <h1>${heading}</h1>
    ${register && verified ? '<p>成员身份已验证。设置本站专用密码，以后就能直接登录。</p>' : ''}
    ${register && !verified ? '<p>首次注册需验证本人账号。在已登记的电脑上双击 <code>web\\open_workspace.bat</code> 可自动验证，或在下方填写一次性验证码。</p>' : ''}
    ${codeOnly ? '<p>在已登记的成员电脑上获取一次性验证码。</p>' : ''}
    <form>
      ${codeOnly ? '' : `<label>成员账号
        <input name="user_id" type="text" autocomplete="username" autocapitalize="none" spellcheck="false"
          placeholder="gz 加 4 或 5 位数字" required maxlength="7" pattern="[gG][zZ][0-9]{4,5}" title="例如 gz1270 或 gz10001"
          ${verified ? `value="${verified}" readonly` : 'autofocus'}></label>`}
      ${codeOnly || (register && !verified) ? `<label>一次性验证码<input name="code" type="password" required maxlength="128" autocomplete="one-time-code" placeholder="仅首次验证需要"></label>` : ''}
      ${codeOnly ? '' : `<label>${register ? '设置本站密码' : '密码'}
        <input name="password" type="password" autocomplete="${passwordMode}" required minlength="10" maxlength="128"
          ${verified ? 'autofocus' : ''} placeholder="${register ? '10 至 128 个字符，请勿复用公司密码' : '请输入本站密码'}"></label>`}
      ${register ? '<label>确认密码<input name="confirm_password" type="password" autocomplete="new-password" required minlength="10" maxlength="128" placeholder="再次输入本站密码"></label>' : ''}
      <p role="alert"></p>
      <button type="submit">${register ? '注册并进入工作空间' : '登录'}</button>
    </form>
    <div class="login-options">
      ${mode === 'login' ? '<button data-mode="register">首次注册</button><button data-mode="code">验证码登录</button>'
        : '<button data-mode="login">返回账号登录</button>'}
    </div>
    ${codeOnly || (register && !verified) ? '<details><summary>如何获取验证码？</summary><p>在能连接中央服的成员电脑上，在 shared-context 目录运行 <code>python web/broker.py</code>。使用独立状态目录时加上 <code>--home 目录路径</code>。验证码两分钟内有效。</p></details>' : ''}
    ${trial ? '<p class="trial-warning">内网联调 · HTTP 会话未加密，仅限可信网络。请使用本站专用密码。</p>' : ''}
    </div>
  </section></main>`
  for (const button of shell.querySelectorAll('[data-mode]')) {
    button.onclick = async () => {
      if (verified) {
        await sessionRequest('logout', {})
        return endSession()
      }
      login(button.dataset.mode)
    }
  }
  const form = shell.querySelector('form')
  form.onsubmit = async event => {
    event.preventDefault()
    const values = Object.fromEntries(new FormData(form))
    const alert = form.querySelector('[role=alert]')
    alert.textContent = ''
    if (register && values.password !== values.confirm_password) {
      alert.textContent = '两次输入的密码不一致'
      form.elements.confirm_password.focus()
      return
    }
    const submit = form.querySelector('button')
    submit.disabled = true
    try {
      if (values.code) values.code = values.code.trim()
      const response = codeOnly ? await sessionRequest('login', values) : await passwordRequest(mode, values)
      if (response.ok) return location.reload()
      alert.textContent = (await response.json()).error
    } catch {
      alert.textContent = '无法完成验证，请刷新页面重试'
    } finally {
      submit.disabled = false
    }
  }
}

function applyProject(data) {
  projects = data.projects
  liveProject = data.current
  liveProject.groups = []
  liveProject.members.sort((left, right) => Number(right.user === viewer) - Number(left.user === viewer))
  lastUpdated = Date.now()
}

async function refreshProject(manual = false) {
  if (refreshing) return
  refreshing = true
  const button = shell.querySelector('[data-action="refresh-project"]')
  if (button) button.disabled = true
  const args = new URLSearchParams({project: liveProject.id})
  if (currentQuery) args.set('q', currentQuery)
  try {
    const response = await fetch(`${api}?${args}`, {cache: 'no-store', signal: AbortSignal.timeout(25000)})
    if (response.status === 401) return endSession()
    if (response.status === 404) return location.replace('/')
    if (!response.ok) throw Error('Project unavailable')
    const data = parseView(await response.text())
    if (data.viewer !== viewer || data.current?.id !== liveProject.id) return location.replace('/')
    if (!manual && (currentItem || overlay.open)) return
    applyProject(data)
    refreshing = false
    render()
    if (manual) {
      notify('已重新获取中央服数据')
      loadInbox()
      if (page === 'changes') loadChangedFiles(true)
    }
  } catch {
    notify('刷新失败，当前仍显示上次获取的数据')
  } finally {
    refreshing = false
    const current = shell.querySelector('[data-action="refresh-project"]')
    if (current) current.disabled = false
  }
}

async function start() {
  const args = new URLSearchParams()
  if (live) {
    if (location.hash.startsWith('#signin=')) {
      const code = location.hash.slice(8)
      history.replaceState(null, '', '/')
      const loginResult = await sessionRequest('login', {code})
      if (!loginResult.ok) return login()
      args.set('enroll', '1')
    }
    const pid = location.hash.slice(1).split('/')[0]
    if (pid) args.set('project', pid)
    currentQuery = new URLSearchParams(location.search).get('q') || ''
    if (currentQuery) args.set('q', currentQuery)
  }
  const response = await fetch(`${api}?${args}`, {cache: 'no-store'})
  if (live && response.status === 401) return login()
  if (!response.ok) throw Error('Demo unavailable')
  const data = parseView(await response.text())
  projects = data.projects
  if (live) {
    viewer = data.viewer
    setTimeout(endSession, data.expires_in * 1000)
    if (data.registered === false) return login('register', viewer)
    if (!data.current) {
      shell.innerHTML = '<div class="loading">当前账号暂无可见项目。<button>退出登录</button></div>'
      shell.querySelector('button').onclick = async () => { await sessionRequest('logout', {}); endSession() }
      return
    }
    applyProject(data)
    if (!location.hash) history.replaceState(null, '', `#${liveProject.id}/home`)
  }
  await loadInbox()
  render()
  connect()
}

start().catch(error => {
  console.error(error)
  shell.innerHTML = `<p class="loading">${live ? '项目不可见或中央服暂不可用。' : '暂时无法打开样例数据。'}<a href="/">返回工作空间</a></p>`
})
