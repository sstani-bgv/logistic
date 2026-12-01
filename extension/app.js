// Мост между страницей приложения и расширением: страница шлёт postMessage, расширение отвечает тем же.
document.documentElement.dataset.atiExt = "1"

addEventListener("message", (e) => {
  if (e.source !== window || e.data?.to !== "ati-ext") return
  const { id, msg } = e.data
  const reply = (res) => postMessage({ from: "ati-ext", id, res }, location.origin)
  chrome.runtime.sendMessage(msg).then(reply, (err) => reply({ error: String(err?.message || err) }))
})
