/** Load the application again, at `path` or where it is. A module of its own, because a test cannot replace window.location. */
export function loadPage(path?: string): void {
  if (path === undefined) window.location.reload()
  else window.location.replace(path)
}
