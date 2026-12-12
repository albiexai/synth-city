import { useEffect, useState } from 'react'
import { Outlet, useLocation } from 'react-router-dom'
import { Header } from './Header'
import { Sidebar } from './Sidebar'
import { Footer } from './Footer'
import { SidebarContext } from '@/contexts/SidebarContext'
import { recordPath } from './recentPages'
import { QuickSwitcher } from './QuickSwitcher'

export function MainLayout() {
  const [collapsed, setCollapsed] = useState(() => window.innerWidth < 768)
  const { pathname, search } = useLocation()
  // The sidebar's Recent list: each page the viewer opens.
  // A route that redirects at once is not recorded: by the write, the browser shows another path.
  useEffect(() => { recordPath(pathname, search, () => window.location.pathname === pathname) }, [pathname, search])

  return (
    <SidebarContext.Provider value={{ collapsed, setCollapsed }}>
      <div className="flex h-screen flex-col bg-gradient-brand">
        <a href="#main-content" className="sr-only focus:not-sr-only focus:p-2">Skip to content</a>
        <Header />
        <div className="flex flex-1 overflow-hidden">
          <Sidebar />
          <QuickSwitcher />
          <main id="main-content" tabIndex={-1} className="relative min-w-0 flex-1 overflow-y-auto p-3 md:p-6">
            <Outlet />
          </main>
        </div>
        <Footer />
      </div>
    </SidebarContext.Provider>
  )
}
