const $ = id => document.getElementById(id)
const all = (selector, root = document) => [...root.querySelectorAll(selector)]
const dialog = document.querySelector('dialog')
let filter = 'all', agent = '', open = '', currentPage = 'x', timer, searchTimer, sequence = 0, online = false
let exchangesEtag = '', appliedQuery = '', idleDelay = 30000
const isActiveView = () => !document.hidden && currentPage === 'x'

function times(root = document) {
  for (const t of all('time', root)) {
    const date = new Date(t.dateTime), age = (Date.now() - date) / 1000
    if (t.dataset.mode === 'ago') {
      t.textContent = age < 60 ? 'just now' : age < 3600 ? Math.floor(age / 60) + ' min ago' :
        age < 86400 ? Math.floor(age / 3600) + ' h ago' : Math.floor(age / 86400) + ' d ago'
    } else {
      const today = date.toDateString() === new Date().toDateString()
      const clock = {hour: '2-digit', minute: '2-digit'}
      t.textContent = t.dataset.mode === 'day' ?
        date.toLocaleDateString('en-GB', {day: 'numeric', month: 'short', year: 'numeric'}) :
        t.dataset.mode && today ? date.toLocaleTimeString('en-GB', clock) :
        date.toLocaleString('en-GB', {day: 'numeric', month: 'short', ...clock})
    }
    t.title = date.toLocaleString()
  }
}

function show() {
  const words = $('search').value.trim().toLowerCase()
  const serverFiltered = words === appliedQuery.toLowerCase()
  let count = 0
  for (const row of all('.list li')) {
    const match = (filter === 'all' || row.dataset[filter] === 'yes') &&
      (!agent || row.dataset.agents.split(' ').includes(agent)) &&
      (serverFiltered || row.dataset.text.includes(words))
    row.hidden = !match
    count += match
    const link = row.firstElementChild
    if (link.hash === '#x/' + open) link.setAttribute('aria-current', 'true')
    else link.removeAttribute('aria-current')
  }
  for (const b of all('[data-filter]')) b.setAttribute('aria-pressed', b.dataset.filter === filter)
  for (const b of all('[data-agent]')) b.setAttribute('aria-pressed', b.dataset.agent === agent)
  $('none').hidden = count > 0 || (!document.querySelector('.list li') && !words)
}

async function request(url, options = {}) {
  const headers = new Headers(options.headers)
  headers.set('X-Requested-With', 'fetch')
  const response = await fetch(url, {...options, headers, signal: AbortSignal.timeout(15000)})
  if (response.ok) return response
  throw new Error({401: 'Your session expired. Reload the page and sign in again.',
    404: 'This exchange no longer exists.', 409: 'This message is still open. Stop it first.', 400: 'Check both agents and the message.'}[response.status] ||
    'The server answered with error ' + response.status + '.')
}

async function load(url, id) {
  const html = await (await request(url)).text()
  return new DOMParser().parseFromString(html, 'text/html').getElementById(id)
}

// Replace a panel without closing what the person opened or losing keyboard focus.
function swap(old, next) {
  for (const d of all('details[open]', old)) next.querySelector('#' + CSS.escape(d.id))?.setAttribute('open', '')
  const active = document.activeElement
  const key = old.contains(active) && (active.id ? '#' + CSS.escape(active.id) :
    active.dataset.agent ? '[data-agent="' + active.dataset.agent + '"]' :
    active.dataset.filter ? '[data-filter="' + active.dataset.filter + '"]' : '')
  const scrolls = all('pre', old).map(p => p.scrollTop)
  old.replaceWith(next)
  all('pre', next).forEach((p, i) => { p.scrollTop = scrolls[i] || 0 })
  times(next)
  if (key) next.querySelector(key)?.focus({preventScroll: true})
}

async function loadExchanges(query) {
  const url = query ? '/ui/partials/exchanges?q=' + encodeURIComponent(query) : '/ui/partials/exchanges'
  const headers = {}
  if (exchangesEtag && query.toLowerCase() === appliedQuery.toLowerCase()) {
    headers['If-None-Match'] = exchangesEtag
  }
  const response = await fetch(url, {headers, signal: AbortSignal.timeout(15000)})
  if (response.status === 304) return null
  if (!response.ok) {
    throw new Error({401: 'Your session expired. Reload the page and sign in again.',
      404: 'This exchange no longer exists.', 409: 'This message is still open. Stop it first.', 400: 'Check both agents and the message.'}[response.status] ||
      'The server answered with error ' + response.status + '.')
  }
  const html = await response.text()
  return {
    el: new DOMParser().parseFromString(html, 'text/html').getElementById('exchanges'),
    etag: response.headers.get('ETag') || '',
  }
}

async function refresh() {
  clearTimeout(timer)
  if (!isActiveView()) return
  const turn = ++sequence, wanted = open, query = $('search').value.trim()
  try {
    const list = await loadExchanges(query)
    const item = wanted && await load('/ui/partials/exchange/' + encodeURIComponent(wanted), 'exchange')
    if (turn !== sequence) return
    if (list) {
      idleDelay = 30000
      exchangesEtag = list.etag
      appliedQuery = query
      swap($('exchanges'), list.el)
      show()
    } else {
      if (online && !wanted) idleDelay = Math.min(120000, idleDelay * 2)
      times($('exchanges'))
    }
    if (item) {
      const old = $('exchange')
      if (old) swap(old, item)
      else { $('detail').replaceChildren(item); times(item) }
    }
    $('error').textContent = ''
  } catch (error) {
    if (turn === sequence) $('error').textContent = (error.name === 'Error' ? error.message :
      'The server cannot be reached.') + ' What you see may be out of date. Trying again.'
  } finally {
    if (turn === sequence && isActiveView()) {
      const idle = online && !wanted ? idleDelay : 30000
      schedule(Number($('exchanges').dataset.active) ? 5000 : idle)
    }
  }
}
function schedule(delay) { clearTimeout(timer); if (isActiveView()) timer = setTimeout(refresh, delay) }

async function read(id) {
  open = id
  document.body.classList.toggle('reading', Boolean(id))
  show()
  if (!id) return
  try {
    const item = await load('/ui/partials/exchange/' + encodeURIComponent(id), 'exchange')
    if (open !== id) return
    $('detail').replaceChildren(item)
    $('detail').scrollTop = 0
    times(item)
    item.querySelector('h2').focus({preventScroll: true})
  } catch (error) {
    const box = document.createElement('p')
    box.textContent = error.name === 'Error' ? error.message : 'The server cannot be reached.'
    $('detail').replaceChildren(box)
  }
}

function navigate() {
  const [name, part = ''] = location.hash.slice(1).split('/')
  const page = ['setup', 'help'].includes(name) ? name : 'x'
  const wasPage = currentPage
  currentPage = page
  for (const main of all('[data-page]')) main.hidden = main.dataset.page !== page
  for (const a of all('nav a')) {
    if (a.hash === '#' + page) a.setAttribute('aria-current', 'page')
    else a.removeAttribute('aria-current')
  }
  if (page === 'x') {
    read(part)
    if (wasPage !== 'x' && !document.hidden) refresh()
  } else {
    clearTimeout(timer)
    clearTimeout(searchTimer)
    document.body.classList.remove('reading')
  }
  if (page === 'setup') {
    const id = all('[data-guide]').some(g => g.dataset.guide === part) ? part : 'dots'
    for (const g of all('[data-guide]')) g.hidden = g.dataset.guide !== id
    for (const a of all('.tabs a')) {
      if (a.hash === '#setup/' + id) a.setAttribute('aria-current', 'true')
      else a.removeAttribute('aria-current')
    }
  }
}

document.addEventListener('click', async event => {
  const button = event.target.closest('button')
  if (!button) return
  if (button.dataset.filter) { filter = button.dataset.filter; show() }
  if (button.dataset.agent) { agent = agent === button.dataset.agent ? '' : button.dataset.agent; show() }
  if (button.dataset.stop) {
    stopBox.dataset.id = button.dataset.stop
    stopBox.querySelector('[role=alert]').textContent = ''
    stopBox.showModal()
  }
  if (button.dataset.again) compose(button)
  if ('copy' in button.dataset) {
    const text = button.previousElementSibling
    try {
      await navigator.clipboard.writeText(text.textContent)
      button.textContent = 'Copied'
      setTimeout(() => { button.textContent = 'Copy' }, 1500)
    } catch {
      getSelection().selectAllChildren(text)
      button.textContent = 'Press Ctrl+C'
    }
  }
})
$('reset').onclick = () => {
  filter = 'all'; agent = $('search').value = ''
  clearTimeout(searchTimer)
  show()
  $('search').focus()
  if (appliedQuery) refresh()
}
$('search').oninput = () => {
  show()
  clearTimeout(searchTimer)
  const query = $('search').value.trim()
  if (query.toLowerCase() === appliedQuery.toLowerCase()) return
  searchTimer = setTimeout(() => { if (isActiveView()) refresh() }, 250)
}

// The same form writes a new message or sends an old one again, by the route it first took.
const form = dialog.querySelector('form'), stopBox = $('stop-box'), intro = $('new-text').textContent
function compose(again) {
  const pair = form.querySelector('fieldset'), was = form.dataset.again || ''
  const id = again?.dataset.again || ''
  if (id || was) form.reset()
  form.dataset.again = id
  form.action = id ? '/ui/again/' + encodeURIComponent(id) : '/ui/dispatch'
  pair.hidden = pair.disabled = Boolean(id)
  $('new-title').textContent = id ? 'Send again' : 'New message'
  $('new-text').textContent = id ? again.dataset.route +
    '. The reply appears here, not in the original chat. Check first that the agent did not already do the work.' : intro
  form.querySelector('[role=alert]').textContent = ''
  if (id) {
    form.elements.title.value = again.dataset.title
    form.elements.instructions.value = document.querySelector('#exchange .from pre').textContent
  }
  dialog.showModal()
}
$('new').onclick = () => compose()
$('close').onclick = () => dialog.close()
$('keep').onclick = () => stopBox.close()
stopBox.querySelector('form').onsubmit = async event => {
  event.preventDefault()
  const send = stopBox.querySelector('.button')
  send.disabled = true
  try {
    await request('/ui/stop/' + encodeURIComponent(stopBox.dataset.id), {method: 'POST'})
    stopBox.close()
    refresh()
  } catch (error) {
    stopBox.querySelector('[role=alert]').textContent = error.name === 'Error' ? error.message :
      'No confirmation from the server. Check the list before trying again.'
  } finally { send.disabled = false }
}
form.onsubmit = async event => {
  event.preventDefault()
  const alert = form.querySelector('[role=alert]')
  const send = form.querySelector('button:not([type])')
  alert.textContent = ''
  send.disabled = true
  try {
    const {id} = await (await request(form.action, {method: 'POST', body: new FormData(form)})).json()
    form.reset()
    dialog.close()
    location.hash = 'x/' + id
    refresh()
  } catch (error) {
    alert.textContent = error.name === 'Error' ? error.message :
      'No confirmation from the server. Check the list before sending again.'
  } finally { send.disabled = false }
}

const stream = new EventSource('/ui/stream')
const status = () => { $('live').dataset.ok = online; $('live').textContent = online ? 'Live' : 'Reconnecting' }
stream.onopen = () => { online = true; status(); schedule(300) }
stream.onerror = () => { online = false; status() }
for (const name of ['task_created', 'agent_woken', 'task_progress', 'task_completed', 'sync_error']) {
  stream.addEventListener(name, () => schedule(250))
}
document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    clearTimeout(timer)
    clearTimeout(searchTimer)
  } else if (currentPage === 'x') {
    refresh()
  }
})
window.onhashchange = navigate
times()
navigate()
schedule(5000)
