addEventListener("message", (e) => {
  if (e.source !== window || e.data?.from !== "ati-hook") return
  chrome.runtime.sendMessage({ type: "captured", body: e.data.body, status: e.data.status, text: e.data.text })
})

chrome.runtime.onMessage.addListener((msg, _sender, reply) => {
  if (msg.type !== "page") return
  const buttons = [...document.querySelectorAll("[class*='pagination'] button, [class*='pagination'] a, [class*='Pagination'] button, [class*='Pagination'] a")]
    .map((el) => ({ el, n: Number(el.textContent.trim()) }))
    .filter((b) => Number.isInteger(b.n) && b.n > 0 && b.n <= msg.page)
  const best = buttons.reduce((a, b) => (!a || b.n > a.n ? b : a), null)
  if (!best || best.n <= (msg.current || 0)) return reply(0)
  best.el.click()
  reply(best.n)
})
