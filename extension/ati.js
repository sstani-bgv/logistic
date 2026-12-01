// Вкладка loads.ati.su: пересылает перехваченную выдачу в расширение и листает страницы кнопками сайта.
addEventListener("message", (e) => {
  if (e.source !== window || e.data?.from !== "ati-hook") return
  chrome.runtime.sendMessage({ type: "captured", body: e.data.body, status: e.data.status, text: e.data.text })
})

chrome.runtime.onMessage.addListener((msg, _sender, reply) => {
  if (msg.type !== "page") return
  const button = [...document.querySelectorAll("[class*='pagination'] button, [class*='pagination'] a, [class*='Pagination'] button, [class*='Pagination'] a")]
    .find((el) => el.textContent.trim() === String(msg.page))
  button?.click()
  reply(!!button)
})
