import { defineConfig } from 'vitepress'

const guideSidebar = [
  {
    text: 'Get Started',
    items: [
      { text: 'Introduction', link: '/guide/' },
      { text: 'Start here: how Synth City works', link: '/guide/how-it-works' },
      { text: 'Installation', link: '/guide/installation' },
      { text: 'Remote Access', link: '/guide/remote-access' },
      { text: 'Installation health', link: '/guide/installation-health' },
      { text: 'Host monitoring', link: '/guide/host-monitoring' },
      { text: 'Quick Start', link: '/guide/quick-start' },
      { text: 'Configure the factory', link: '/guide/configure-the-factory' },
    ],
  },
  {
    text: 'Operate & Maintain',
    items: [
      { text: 'Factory Operating Model', link: '/guide/operating-model' },
      { text: 'Autonomous GitHub Dispatch', link: '/autonomy' },
      { text: 'Dependencies Between Issues', link: '/guide/dependencies' },
      { text: 'Supervised Factory Playbook', link: '/guide/supervised-factory-playbook' },
      { text: 'Supervisor Guide', link: '/guide/supervisor-guide' },
      { text: 'Chat with your Supervisor', link: '/features/supervisor-chat' },
      { text: 'Connect Slack', link: '/guide/connect-slack' },
      { text: 'Security Model', link: '/guide/security' },
      { text: 'Upgrades & Factory Backups', link: '/guide/upgrades-and-backups' },
      { text: 'Moving to v4.0.0', link: '/guide/migration-v4' },
      { text: 'Troubleshooting', link: '/guide/troubleshooting' },
      { text: 'Isolated Runtime Kit', link: '/guide/isolated-runtime-kit' },
      { text: 'Factory Audit & Metrics', link: '/guide/factory-audit-and-metrics' },
      { text: 'Architecture', link: '/guide/architecture' },
      { text: 'Contributing', link: '/guide/contributing' },
    ],
  },
]

const productSidebar = [
  {
    text: 'Product',
    items: [
      { text: 'Overview', link: '/features/dashboard' },
      { text: 'Work', link: '/features/work' },
      { text: 'Repositories', link: '/features/repositories' },
      { text: 'Teams', link: '/features/agent-teams' },
      { text: 'Charter Templates', link: '/features/charter-templates' },
      { text: 'Live sessions (Agent Bridge)', link: '/features/agent-bridge' },
      { text: 'Harnesses', link: '/features/harnesses' },
      { text: 'Codex CLI Integration', link: '/guide/multi-provider-codex-v2' },
      { text: 'Agent Mail', link: '/features/agent-mail' },
      { text: 'External Agent Orchestration', link: '/features/external-agent-orchestration' },
      { text: 'Insights (Retrospectives & Audit)', link: '/features/insights' },
      { text: 'Client Previews (TUI & Android)', link: '/features/clients' },
    ],
  },
  {
    text: 'Native Harness Settings',
    collapsed: true,
    items: [
      { text: 'Folders', link: '/features/folders' },
      { text: 'Config', link: '/features/config' },
      { text: 'MCP Servers', link: '/features/mcp-servers' },
      { text: 'Commands', link: '/features/commands' },
      { text: 'Plugins', link: '/features/plugins' },
      { text: 'Hooks', link: '/features/hooks' },
      { text: 'Permissions', link: '/features/permissions' },
      { text: 'Agents & Skills', link: '/features/agents-skills' },
      { text: 'Memory', link: '/features/memory' },
      { text: 'Output Styles', link: '/features/output-styles' },
      { text: 'Status Line', link: '/features/statusline' },
      { text: 'Sessions', link: '/features/sessions' },
      { text: 'Plans', link: '/features/plans' },
      { text: 'Context Window', link: '/features/context' },
      { text: 'Usage Tracking', link: '/features/usage' },
      { text: 'Backup & Restore', link: '/features/backup' },
    ],
  },
]

const referenceSidebar = [
  {
    text: 'Reference',
    items: [
      { text: 'Environment Variables & Config', link: '/reference/environment-variables' },
      { text: 'Glossary', link: '/guide/glossary' },
      { text: 'Changelog', link: '/changelog' },
    ],
  },
  {
    text: 'Factory & Core APIs',
    items: [
      { text: 'API Overview & Auth', link: '/api/' },
      { text: 'System, Health & Harness Scope', link: '/api/system' },
      { text: 'Factory', link: '/api/factory' },
      { text: 'Campaigns & Retrospectives', link: '/api/campaigns' },
      { text: 'Agent Teams', link: '/api/agent-teams' },
      { text: 'Agent Mail & External Actors', link: '/api/agent-mail' },
      { text: 'Live sessions (Agent Bridge)', link: '/api/agent-bridge' },
      { text: 'Providers', link: '/api/providers' },
      { text: 'Config & Codex Config', link: '/api/config' },
      { text: 'Projects (Folders)', link: '/api/projects' },
    ],
  },
  {
    text: 'Native Harness APIs',
    collapsed: true,
    items: [
      { text: 'MCP Servers', link: '/api/mcp' },
      { text: 'Commands', link: '/api/commands' },
      { text: 'Plugins', link: '/api/plugins' },
      { text: 'Hooks', link: '/api/hooks' },
      { text: 'Permissions', link: '/api/permissions' },
      { text: 'Agents', link: '/api/agents' },
      { text: 'Sessions', link: '/api/sessions' },
      { text: 'Context', link: '/api/context' },
      { text: 'Plans', link: '/api/plans' },
      { text: 'Output Styles', link: '/api/output-styles' },
      { text: 'Status Line', link: '/api/statusline' },
      { text: 'Usage', link: '/api/usage' },
      { text: 'Memory', link: '/api/memory' },
      { text: 'Backup', link: '/api/backup' },
      { text: 'CC Bridge (Legacy)', link: '/api/cc-bridge' },
    ],
  },
]

export default defineConfig({
  title: 'Albiex Synth City',
  description: 'Documentation for Albiex Synth City — run teams of AI coding agents on your GitHub backlog, with review built in',
  appearance: 'force-dark',
  base: '/docs/',
  srcExclude: [
    'plans/**',
    'superpowers/**',
    'deploy/**',
  ],
  head: [
    ['link', { rel: 'icon', type: 'image/svg+xml', href: '/docs/favicon.svg' }],
  ],

  themeConfig: {
    logo: { src: '/albiex-logo-compact-dark.svg', alt: 'Albiex Synth City' },
    siteTitle: false,

    nav: [
      // The docs are served under albiex.org/docs; this is the way back to the main site.
      { text: '← albiex.org', link: 'https://albiex.org/', target: '_self', noIcon: true },
      { text: 'Get Started', link: '/guide/how-it-works' },
      { text: 'Guides', link: '/guide/operating-model' },
      { text: 'Product', link: '/features/dashboard' },
      { text: 'Reference', link: '/api/' },
      {
        text: 'Product source',
        link: 'https://github.com/albiexai/synth-city/tree/master',
      },
    ],

    sidebar: {
      '/guide/glossary': referenceSidebar,
      '/guide/multi-provider-codex-v2': productSidebar,
      '/guide/': guideSidebar,
      // autonomy.md and changelog.md live at the docs root, so no prefix above matches them;
      // without these keys VitePress renders both pages with no sidebar.
      '/autonomy': guideSidebar,
      '/features/': productSidebar,
      '/reference/': referenceSidebar,
      '/changelog': referenceSidebar,
      '/api/': referenceSidebar,
    },

    socialLinks: [
      { icon: 'github', link: 'https://github.com/albiexai/synth-city' },
    ],

    search: {
      provider: 'local',
    },

    editLink: {
      pattern: 'https://github.com/albiexai/synth-city/edit/master/docs/:path',
      text: 'Edit this page on GitHub',
    },

    footer: {
      message: 'Released under the MIT License.',
      copyright: 'Copyright © 2026 Albiex Synth City Contributors',
    },
  },
})
