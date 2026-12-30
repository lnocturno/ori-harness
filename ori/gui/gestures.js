// Keep native list scrolling until the user pulls down at the top.
export function pullToRefresh(list, indicator, enabled, refresh) {
  let start, ready
  function reset() {
    start = null
    ready = false
    indicator.hidden = true
    indicator.textContent = ""
    indicator.style.height = ""
  }
  list.addEventListener("touchstart", event => {
    reset()
    if (enabled() && list.scrollTop <= 0 && event.touches.length === 1) {
      start = event.touches[0]
    }
  }, { passive: true })
  list.addEventListener("touchmove", event => {
    if (!start) return
    const finger = event.touches[0]
    if (event.touches.length !== 1 || list.scrollTop > 0 || !enabled()) return reset()
    const offset = finger.clientY - start.clientY
    if (offset < 0 || Math.abs(finger.clientX - start.clientX) > offset) return reset()
    if (event.cancelable) event.preventDefault()
    if (offset < 10 && indicator.hidden) return
    indicator.hidden = false
    indicator.style.height = Math.min(60, offset * 0.55) + "px"
    const reached = offset >= 84
    if (reached !== ready || !indicator.textContent) {
      indicator.textContent = reached ? "Release to refresh" : "Pull to refresh"
    }
    ready = reached
  }, { passive: false })
  list.addEventListener("touchend", () => {
    if (ready && enabled()) refresh()
    reset()
  })
  list.addEventListener("touchcancel", reset)
  return reset
}

// Only the sheet handle tracks drags. Lists and buttons keep their native gestures.
export function dragToDismiss(handle, sheet, dismiss) {
  let pointer, start, offset
  handle.addEventListener("pointerdown", event => {
    if (!event.isPrimary || event.button || event.target.closest("button")) return
    handle.setPointerCapture(event.pointerId)
    pointer = event.pointerId
    start = event.clientY
    offset = 0
  })
  handle.addEventListener("pointermove", event => {
    if (event.pointerId !== pointer) return
    offset = Math.max(0, event.clientY - start)
    sheet.style.transform = `translateY(${offset}px)`
  })
  handle.addEventListener("lostpointercapture", event => {
    if (pointer !== event.pointerId) return
    pointer = null
    sheet.style.transform = ""
  })
  handle.addEventListener("pointerup", event => {
    if (event.pointerId === pointer && offset > Math.min(100, sheet.clientHeight / 4)) dismiss()
  })
}
