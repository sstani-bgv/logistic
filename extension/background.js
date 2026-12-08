let tabId = null
let lastUrl = ""
const waiters = new Map()
const early = new Map()

const camel = (v) => Array.isArray(v) ? v.map(camel)
  : v && typeof v === "object" ? Object.fromEntries(Object.entries(v).map(([k, x]) => [k.replace(/_(\w)/g, (_, c) => c.toUpperCase()), camel(x)]))
  : v
const pause = (min, max) => new Promise((r) => setTimeout(r, min + Math.random() * (max - min)))

function capture(page) {
  if (early.has(page)) {
    const c = early.get(page)
    early.delete(page)
    return Promise.resolve(c)
  }
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => { waiters.delete(page); reject(new Error("АТИ не ответил за 40 с")) }, 40000)
    waiters.set(page, (c) => { clearTimeout(timer); resolve(c) })
  })
}

async function tabAlive() {
  return tabId !== null && (await chrome.tabs.get(tabId).catch(() => null)) !== null
}

async function open(url) {
  if (await tabAlive()) await pause(1500, 4000)
  early.clear()
  const first = capture(1)
  if (!(await tabAlive())) {
    tabId = (await chrome.tabs.create({ url, active: false })).id
    return first
  }
  const tab = await chrome.tabs.get(tabId)
  if (tab.url === url) await chrome.tabs.reload(tabId)
  else await chrome.tabs.update(tabId, { url })
  return first
}

function result(c) {
  if (c.status >= 400) throw new Error(`АТИ ответил ошибкой ${c.status}`)
  return { data: JSON.parse(c.text) }
}

async function search(body) {
  const url = "https://loads.ati.su/#?filter=" + encodeURIComponent(JSON.stringify(camel(body.filter))) + "&version=v2"
  if (body.page === 1 || url !== lastUrl || !(await tabAlive())) {
    const c = await open(url)
    lastUrl = url
    if (body.page === 1) return result(c)
  }
  early.clear()
  let current = 0
  while (true) {
    const target = body.page
    const clicked = await chrome.tabs.sendMessage(tabId, { type: "page", page: target, current }).catch(() => 0)
    if (!clicked) throw new Error(`на АТИ нет кнопки страницы ${target}`)
    const c = await capture(clicked)
    if (clicked === target) return result(c)
    current = clicked
    await pause(1500, 4000)
  }
}

chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  if (msg.type === "captured") {
    if (sender.tab?.id !== tabId) return
    let page = 1
    try { page = JSON.parse(msg.body).page || 1 } catch {}
    const w = waiters.get(page)
    if (w) { w(msg); waiters.delete(page) } else early.set(page, msg)
    return
  }
  if (msg.type === "search") {
    search(msg.body).then(reply, (e) => reply({ error: e.message }))
    return true
  }
  if (msg.type === "close") {
    if (tabId !== null) chrome.tabs.remove(tabId).catch(() => {})
    tabId = null
    lastUrl = ""
    reply(true)
  }
})
