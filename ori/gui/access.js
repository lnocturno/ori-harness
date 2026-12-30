const $ = selector => document.querySelector(selector)
const dialog = $("#access")
const login = $("#login")
const invite = $("#invite")
const message = $("#pair-message")
const digits = $("#code")
const code = location.hash.match(/^#pair=(\d{8})$/)?.[1]
if (code) history.replaceState(null, "", "/")

async function post(path, headers = {}) {
  const response = await fetch(path, { method: "POST", headers: { "X-ORI-View": "1", ...headers } })
  const data = await response.json()
  if (!response.ok) throw new Error(data.error)
  return data
}

export function access(mode) {
  if (mode) {
    $("#pair").hidden = mode !== "desktop"
    $("#signout").hidden = mode !== "phone"
  }
  if (!$("#pair").hidden && location.hash === "#phone") {
    history.replaceState(null, "", "/")
    $("#pair").click()
  }
}

export function requestCode() {
  $("#access-title").textContent = "Connect to ORI"
  login.hidden = false
  invite.hidden = true
  digits.value = code || ""
  dialog.oncancel = event => event.preventDefault()
  dialog.showModal()
  if (!code) digits.focus()
}

login.onsubmit = async event => {
  event.preventDefault()
  const button = login.querySelector("button")
  button.disabled = true
  try {
    await post("/pair", { "X-ORI-Code": digits.value })
    location.reload()
  } catch (error) {
    button.disabled = false
    message.textContent = error.message
    digits.select()
  }
}

let expiry
$("#pair").onclick = async () => {
  $("#access-title").textContent = "Pair phone"
  message.textContent = ""
  login.hidden = true
  invite.hidden = false
  $("#pair").disabled = true
  try {
    const data = await post("/pair")
    $("#qr").hidden = !data.qr
    if (data.qr) $("#qr").src = "data:image/png;base64," + data.qr
    $("#digits").textContent = data.code.slice(0, 4) + " " + data.code.slice(4)
    $("#address").textContent = data.url
    $("#fingerprint").textContent = data.fingerprint
    expiry = setTimeout(() => {
      $("#qr").hidden = true
      $("#digits").textContent = "Expired"
      message.textContent = "Close and select Pair phone again for a new code."
    }, 300000)
  } catch (error) {
    invite.hidden = true
    message.textContent = error.message
  } finally {
    $("#pair").disabled = false
    dialog.showModal()
  }
}

$("#done").onclick = () => dialog.close()
dialog.onclose = () => {
  clearTimeout(expiry)
  $("#qr").removeAttribute("src")
  $("#digits").textContent = ""
}

$("#signout").onclick = $("#revoke").onclick = async () => {
  try {
    await post("/disconnect")
    location.reload()
  } catch (error) {
    if (dialog.open) message.textContent = error.message
    else $($("#desk").hidden ? "#alerts" : "#desk-message").textContent = error.message
  }
}
