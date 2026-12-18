import { avatar, icon } from './icons.js'

const shell = document.querySelector('#shell')
const overlay = document.querySelector('#overlay')
const live = Boolean(document.documentElement.dataset.live)
const api = live ? '/api/live' : '/api/demo'
const storageKey = live ? 'sc-live' : 'sc-demo'
let viewer = ''
let currentQuery = ''
let liveProject
const escapeText = text => text.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;')
  .replaceAll('"', '&quot;').replaceAll("'", '&#39;')
const parseView = text => JSON.parse(text, (key, value) => typeof value === 'string' ? escapeText(value) : value)
const savedKey = () => live ? `${storageKey}:${viewer}:${project.id}` : `${storageKey}:${project.id}`
const labels = {
  home: '项目概览', work: '工作进度', designs: '设计演进', docs: '项目知识',
  members: '团队成员', methods: '个人蒸馏', activity: '最近动态', saved: '我的收藏', feedback: '同步给我',
}
const intentTypes = {
  bug_diagnosis: { label: 'Bug 诊断', icon: 'bug', problem: '实际表现', goal: '预期表现' },
  experience_optimization: { label: '体验优化', icon: 'methods', problem: '当前体验', goal: '优化目标' },
  new_feature_design: { label: '新功能设计', icon: 'designs', problem: '用户需求', goal: '目标玩法' },
  feasibility_validation: { label: '可行性验证', icon: 'lens', problem: '待验证问题', goal: '验证目标' },
}
const feedbackFilters = { all: '全部', unread: '未读', ...Object.fromEntries(Object.entries(intentTypes).map(([key, info]) => [key, info.label])) }
const materialLabels = { image: '图片', video: '视频', document: '网页' }
const counts = { work: '工作项', designs: '设计方案', docs: '项目知识', methods: '个人蒸馏' }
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
let originalRequest
let mailbox = null
let inboxLoading = false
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
        ${navSection('工作空间', ['home', 'work', 'designs', 'feedback', 'docs', 'members'])}
        ${navSection('团队空间', ['methods', 'activity', 'saved'])}
      </nav>
      <div class="sidebar-footer">
        ${live ? '<button data-action="logout">退出登录</button>' : ''}
        <button data-action="help" title="使用帮助">${icon('help')}<span>使用帮助</span></button>
        <div class="demo-label"><i></i><span>${live ? '中央服 · 只读' : '演示环境 · 只读'}</span></div>
      </div>
    </aside>
    <div class="workspace">
      <header>
        <button class="square" data-action="nav" aria-label="切换侧栏">${icon('panel', 19)}</button>
        <div class="breadcrumbs"><a href="${pageLink('home')}">${project.name}</a>${icon('right', 14)}<b>${labels[page]}</b></div>
        <button class="search" data-action="search" aria-label="搜索当前项目">${icon('search')}<span>搜索工作项、知识、成员…</span><kbd>Ctrl K</kbd></button>
        <button class="square bell ${pending().length ? 'has-news' : ''}" data-action="news" aria-label="通知，${pending().length} 条未读事项">${icon('bell', 20)}</button>
        <a class="profile" href="${detailLink(project.members[0])}" title="当前成员">${avatar(project.members[0], 32)}<span>${project.members[0].title}</span></a>
      </header>
      <main>${content}</main>
    </div>`
}

function hero() {
  if (live) return `<section class="hero"><h1>${project.name}</h1><p class="milestone">
    ${project.governance === 'public' ? '公共项目' : '私有治理项目'} · 当前授权视图</p>
    <a href="${pageLink('members')}" class="people">${icon('users')}查看相关成员 ${icon('right', 14)}</a></section>`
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
    const items = byKind(kind)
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

function itemCard(item) {
  if (item.kind === 'feedback') {
    const sender = senderOf(item)
    return `<a class="card knowledge-card feedback-card" href="${detailLink(item)}">
      <div class="knowledge-top">${badge(item)}<span>${item.context || group(item.group).name}</span></div>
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
  return `<a class="card knowledge-card ${compact ? 'compact-card' : ''}" href="${detailLink(item)}">
    <div class="knowledge-top">${badge(item)}<span>${item.context || icon(module.icon, 15) + module.name}</span></div>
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

function listing() {
  let content
  if (page === 'feedback') {
    content = feedbackList()
  } else if (page === 'members') {
    content = cardGrid(project.members)
  } else if (page === 'activity') {
    content = cardGrid(recent(), '暂无可见动态。')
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
    <a href="${detailLink(item)}" ${original ? '' : 'aria-current="page"'}>摘要</a>
    <a href="${detailLink(item, true)}" ${original ? 'aria-current="page"' : ''}>${icon('docs', 16)}查看原文${item.material_kinds?.length ? ` · ${item.material_kinds.length} 份材料` : ''}</a>
    <span>${format} · ${live ? '中央服' : '样例'}</span>
  </nav>`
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
      <p class="provenance ${item.inferred ? 'inferred' : ''}">${item.inferred ? '系统推断，使用前建议向本人确认。' : '本人确认'}</p>
      <h3>${info.prompt}</h3><p>${item.text}</p>
      ${item.advice ? `<h3>${live ? '个人经验' : info.action}</h3><p>${item.advice}</p>` : ''}
      ${item.boundary ? `<h3>适用边界</h3><p>${item.boundary}</p>` : ''}
      <a class="handbook-link" href="${pageLink('methods', 'owner=' + person.id)}">${icon('methods')}查看${person.title}的个人蒸馏 ${icon('right', 15)}</a>`
    related = byKind('methods').filter(record => record.owner === person.id && record.id !== item.id)
  } else {
    body = `${badge(item)}<h1>${item.title}</h1>
      <div class="meta"><a href="${detailLink(person)}">${avatar(person, 25)}${person.title}</a> · ${item.context || module.name} · ${item.date}</div>`
    body += readerTabs(item, original)
    if (original) {
      body += '<div id="source" aria-live="polite">正在读取原文…</div>'
    } else if (live) {
      body += `<h3>${item.status || '内容摘要'}</h3><p>${item.text || '暂无摘要'}</p>`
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

async function readOriginal(item) {
  const target = shell.querySelector('#source')
  if (!target) return
  originalRequest?.abort()
  const request = new AbortController()
  originalRequest = request
  const timeout = setTimeout(() => request.abort(), 10000)
  try {
    const operation = live && item.kind === 'feedback' ? 'handoff' : 'source'
    const response = await fetch(`${api}/${operation}/${project.id}/${item.id}`, { signal: request.signal })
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
    if (source.format === 'article' || source.format === 'handoff') {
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
  params.delete('item')
  params.delete('view')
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
      (['docs', 'designs'].includes(page) && /资料|工作区/.test(message)))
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
  if (original) readOriginal(item)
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

function connect() {
  const actions = {
    logout: async () => {
      await sessionRequest('logout', {})
      localStorage.setItem('sc-live:logout', String(Date.now()))
      endSession()
    },
    close: closeDialog,
    search: showSearch,
    save: saveItem,
    retry: () => readOriginal(currentItem),
    copy: copyLink,
    nav: () => document.body.classList.toggle(matchMedia('(max-width: 780px)').matches ? 'nav-open' : 'compact'),
    switch: () => showDialog('切换项目', `<div class="choices">${projects.map(entry => `
      <a href="#${entry.id}/home"><span class="thumbnail ${entry.id}"></span>${entry.name}${unreadCount(entry)}${entry === project ? icon('check') : ''}</a>`).join('')}</div>`),
    news: notifications,
    'refresh-inbox': loadInbox,
    'read-all': () => {
      markRead(pending())
      render()
      notify('当前项目的同步事项已全部标为已读')
    },
    help: () => showDialog('使用帮助', live ? `<article><h2>中央服 · 只读访问</h2>
      <p>点击左侧项目名称切换项目。按 Ctrl K 筛选当前结果，按回车重新查询中央服。</p>
      <p>页面展示本次授权查询结果。成员和个人蒸馏按项目可见范围展示，收件箱最多查询最近 50 条。刷新页面获取最新数据。</p>
      <p>离开共享设备前请退出登录。收藏和已读记录仅保存在当前浏览器。</p></article>` : `<article><h2>团队工作空间 · 只读演示</h2>
      <p>这里的项目、人员和记录均为虚构样例，数据截至 2026 年 12 月 18 日。点击左上角的项目名称可切换项目。</p>
      <p>进度按已验收的工作项占比计算。概览曲线展示 12 月 1 日至 18 日每天及前两天内更新的记录数，按每条记录最近一次更新计算。</p>
      <p>按 Ctrl K 搜索当前项目，按 Esc 关闭弹窗。在详情中可以复制链接，收藏保存在当前浏览器。</p></article>`),
  }
  document.addEventListener('click', event => {
    const action = event.target.closest('[data-action]')?.dataset.action
    if (action) actions[action]()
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
    if (event.target.id !== 'group') return
    params.delete('p')
    if (event.target.value) params.set('group', event.target.value)
    else params.delete('group')
    location.hash = pageLink(page, params.toString())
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
  const refreshInbox = () => { if (!document.hidden || live) loadInbox() }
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
  const response = await fetch(`${api}?${args}`)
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
    liveProject = data.current
    liveProject.groups = []
    liveProject.members.sort((left, right) => Number(right.user === viewer) - Number(left.user === viewer))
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
