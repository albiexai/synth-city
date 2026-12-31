import { useEffect, type RefObject } from 'react'

export interface PaneSize { cols: number; rows: number }

const SETTLE_MS = 300
// xterm draws its scrollbar over the last columns, and its own fit addon leaves this much room.
const SCROLLBAR_WIDTH = 14

/** The columns and rows that fit into the visible part of the page. The controller sets the limits. */
function sizeOfWindow(section: HTMLElement, box: HTMLElement, pane: PaneSize): PaneSize | null {
  const screen = box.querySelector('.xterm-screen')?.getBoundingClientRect()
  if (!screen || screen.width <= 0 || screen.height <= 0) return null
  const page = section.closest('main')
  const padding = page ? parseFloat(getComputedStyle(page).paddingTop) + parseFloat(getComputedStyle(page).paddingBottom) : 0
  // The box grows with its rows, so its own height says nothing about the window.
  const height = (page?.clientHeight ?? window.innerHeight) - (padding || 0) - (section.getBoundingClientRect().height - screen.height)
  const cols = Math.floor((box.clientWidth - SCROLLBAR_WIDTH) / (screen.width / pane.cols))
  const rows = Math.floor(height / (screen.height / pane.rows))
  return { cols: Math.max(cols, 1), rows: Math.max(rows, 1) }
}

/**
 * While the person types, the pane takes the size of their window (#3563). The size goes out when typing starts and
 * when the window has kept a new size for a moment. A size message from the controller never causes one.
 */
export function useWindowSizeWhileTyping(
  typing: boolean, section: RefObject<HTMLElement | null>, box: RefObject<HTMLElement | null>,
  pane: RefObject<PaneSize | null>, send: (size: PaneSize) => void,
) {
  useEffect(() => {
    const sectionElement = section.current, boxElement = box.current
    if (!typing || !sectionElement || !boxElement) return
    let last: PaneSize | null = null
    let timer: number | undefined
    function report() {
      const size = pane.current && sizeOfWindow(sectionElement!, boxElement!, pane.current)
      if (!size || (size.cols === last?.cols && size.rows === last.rows)) return
      last = size
      send(size)
    }
    function settle() {
      window.clearTimeout(timer)
      timer = window.setTimeout(report, SETTLE_MS)
    }
    report()
    const observer = new ResizeObserver(settle) // the sidebar changes the box without a change of the window
    observer.observe(boxElement)
    window.addEventListener('resize', settle)
    return () => {
      window.clearTimeout(timer)
      observer.disconnect()
      window.removeEventListener('resize', settle)
    }
  }, [typing, section, box, pane, send])
}
