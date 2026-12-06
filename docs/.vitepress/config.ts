import { defineConfig } from 'vitepress'

const guideSidebar = [
  {
    text: 'Guide',
    items: [
      { text: 'Introduction', link: '/guide/' },
      { text: 'Start here: how Synth City works', link: '/guide/how-it-works' },
      { text: 'Installation', link: '/guide/installation' },
      { text: 'Quick Start', link: '/guide/quick-start' },
      { text: 'Configure the factory', link: '/guide/configure-the-factory' },
      { text: 'Security model', link: '/guide/security' },
      { text: 'Upgrades & Factory Backups', link: '/guide/upgrades-and-backups' },
      { text: 'Moving to v4.0.0', link: '/guide/migration-v4' },
      { text: 'Troubleshooting', link: '/guide/troubleshooting' },
      { text: 'Environment Variables', link: '/reference/environment-variables' },
      { text: 'Autonomous GitHub Dispatch', link: '/autonomy' },
      { text: 'Factory Operating Model', link: '/guide/operating-model' },
      { text: 'Supervised Factory Playbook', link: '/guide/supervised-factory-playbook' },
      { text: 'Supervisor guide', link: '/guide/supervisor-guide' },
      { text: 'Architecture', link: '/guide/architecture' },
      { text: 'Multi-Provider & Codex CLI', link: '/guide/multi-provider-codex-v2' },
      { text: 'Factory Audit & Metrics', link: '/guide/factory-audit-and-metrics' },
      { text: 'Isolated Runtime Kit', link: '/guide/isolated-runtime-kit' },
      { text: 'Contributing', link: '/guide/contributing' },
      { text: 'Glossary', link: '/guide/glossary' },
      { text: 'Changelog', link: '/changelog' },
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
      { text: 'Guide', link: '/guide/' },
      { text: 'Features', link: '/features/dashboard' },
      { text: 'API Reference', link: '/api/' },
      {
        text: 'Product source',
        link: 'https://github.com/albiexai/synth-city/tree/master',
      },
    ],

    sidebar: {
      '/guide/': guideSidebar,
      '/reference/': guideSidebar,
      // autonomy.md and changelog.md live at the docs root, so no prefix above matches them;
      // without these keys VitePress renders both pages with no sidebar.
      '/autonomy': guideSidebar,
      '/changelog': guideSidebar,
      '/features/': [
        {
          text: 'Features',
          items: [
            { text: 'Overview', link: '/features/dashboard' },
            { text: 'Work', link: '/features/work' },
            { text: 'Repositories', link: '/features/repositories' },
            { text: 'Insights (Retrospectives & Audit)', link: '/features/insights' },
            { text: 'Harnesses', link: '/features/harnesses' },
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
            { text: 'Live sessions (Agent Bridge)', link: '/features/agent-bridge' },
            { text: 'Agent Mail', link: '/features/agent-mail' },
            { text: 'Teams', link: '/features/agent-teams' },
            { text: 'Charter Templates', link: '/features/charter-templates' },
            { text: 'External Agent Orchestration', link: '/features/external-agent-orchestration' },
            { text: 'Usage Tracking', link: '/features/usage' },
            { text: 'Backup & Restore', link: '/features/backup' },
            { text: 'Client Previews (TUI & Android)', link: '/features/clients' },
          ],
        },
      ],
      '/api/': [
        {
          text: 'API Reference',
          items: [
            { text: 'Overview', link: '/api/' },
            { text: 'System & Health', link: '/api/system' },
            { text: 'Factory', link: '/api/factory' },
            { text: 'Campaigns', link: '/api/campaigns' },
            { text: 'Projects', link: '/api/projects' },
            { text: 'Config', link: '/api/config' },
            { text: 'Providers', link: '/api/providers' },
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
            { text: 'Agent Bridge', link: '/api/agent-bridge' },
            { text: 'Agent Mail', link: '/api/agent-mail' },
            { text: 'Agent Teams', link: '/api/agent-teams' },
            { text: 'CC Bridge', link: '/api/cc-bridge' },
            { text: 'Usage', link: '/api/usage' },
            { text: 'Memory', link: '/api/memory' },
            { text: 'Backup', link: '/api/backup' },
          ],
        },
      ],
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
