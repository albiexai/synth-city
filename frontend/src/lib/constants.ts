export const API_BASE_URL = import.meta.env.VITE_API_URL || '/api/v1/'

export const DOCS_URL = 'https://albiex.org/docs'

/** The pages of the docs site that the app links to. Each target is named once, here. */
export const DOC_PATHS = {
  charterTemplates: '/features/charter-templates',
  installationConfiguration: '/guide/installation#configuration',
  autonomy: '/autonomy',
  githubSignIn: '/guide/remote-access#set-up-the-server',
  factoryAudit: '/guide/factory-audit-and-metrics',
  supervisorLimits: '/guide/supervisor-guide#permission-limits',
} as const

export const docsUrl = (path = '/') => `${DOCS_URL}${path.startsWith('/') ? path : `/${path}`}`

export const CLICKABLE_CARD = 'cursor-pointer border-2 hover:border-primary/50 transition-colors focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-hidden'

export const MODAL_SIZES = {
  SM: 'max-w-2xl max-h-[80vh] overflow-y-auto',
  MD: 'max-w-3xl max-h-[85vh]',
  LG: 'max-w-4xl max-h-[90vh]',
} as const
