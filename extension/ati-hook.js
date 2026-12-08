(() => {
  if (location.hash.includes("filter=")) {
    document.cookie = "itemsPerPage=; path=/; max-age=0"
    document.cookie = `itemsPerPage=; path=/; domain=${location.hostname}; max-age=0`
    document.cookie = "itemsPerPage=100; path=/; domain=.ati.su; max-age=31536000; SameSite=Lax"
  }
  const SEARCH = /\/webapi\/(public\/)?v1\.0\/loads\/search(\?|$)/
  const emit = (body, status, text) => postMessage({ from: "ati-hook", body: String(body ?? ""), status, text }, location.origin)

  const open = XMLHttpRequest.prototype.open
  const send = XMLHttpRequest.prototype.send
  XMLHttpRequest.prototype.open = function (method, url) {
    this.__atiSearch = SEARCH.test(String(url))
    return open.apply(this, arguments)
  }
  XMLHttpRequest.prototype.send = function (body) {
    if (this.__atiSearch) this.addEventListener("loadend", () =>
      emit(body, this.status, this.responseType === "json" ? JSON.stringify(this.response) : this.responseText))
    return send.apply(this, arguments)
  }

  const fetch0 = window.fetch
  window.fetch = async function (input, init) {
    const r = await fetch0.apply(this, arguments)
    if (SEARCH.test(typeof input === "string" ? input : input.url)) r.clone().text().then((t) => emit(init?.body, r.status, t))
    return r
  }
})()
