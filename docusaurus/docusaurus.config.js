// @ts-check
import fs from 'node:fs';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import {themes as prismThemes} from 'prism-react-renderer';
 
const __dirname = path.dirname(fileURLToPath(import.meta.url));
 
/**
 * Isolated single-portal build selector.
 * Matches DevOps Pipeline 4 (DOCS_PORTAL=user | client | admin) and local PORTAL=...
 */
const RAW_PORTAL = (process.env.DOCS_PORTAL || process.env.PORTAL || 'user').toLowerCase();
 
/** @type {Record<string, 'user' | 'client' | 'admin'>} */
const PORTAL_ALIASES = {
  user: 'user',
  public: 'user',
  govcon360: 'user',
  client: 'client',
  asponte: 'client',
  admin: 'admin',
};
const PORTAL = PORTAL_ALIASES[RAW_PORTAL];
 
if (!PORTAL) {
  throw new Error(
    `Invalid DOCS_PORTAL/PORTAL="${RAW_PORTAL}". Expected one of: user, client, admin`
  );
}
 
/**
 * Resolve baseUrl for GitHub Pages subpath hosting (build-all/user, build-all/client, build-all/admin).
 * - Override explicitly anytime with DOCS_BASE_URL (e.g. "/user/" for custom domain, "/" for root).
 * - In GitHub Actions without DOCS_BASE_URL, defaults to "/<repo-name>/<portal>/".
 * - Locally without env vars, defaults to "/".
 */
const githubRepoName = process.env.GITHUB_REPOSITORY
  ? process.env.GITHUB_REPOSITORY.split('/')[1]
  : null;
const baseUrl =
  process.env.DOCS_BASE_URL ||
  (githubRepoName ? `/${githubRepoName}/${PORTAL}/` : '/');
 
/**
 * @param {string} docsPath
 * @param {string} relDir
 * @returns {boolean}
 */
function hasDocs(docsPath, relDir) {
  const fullDir = path.resolve(__dirname, docsPath, relDir);
  if (!fs.existsSync(fullDir)) return false;
  /** @type {string[]} */
  const stack = [fullDir];
  while (stack.length > 0) {
    const current = stack.pop();
    if (!current) continue;
    for (const entry of fs.readdirSync(current, {withFileTypes: true})) {
      if (entry.isDirectory()) {
        stack.push(path.join(current, entry.name));
      } else if (/\.(md|mdx)$/i.test(entry.name)) {
        return true;
      }
    }
  }
  return false;
}
 
/**
 * @typedef {{type: 'docSidebar', sidebarId: string, position: 'left', label: string}} SidebarNavItem
 * @param {string} docsPath
 * @param {string} relDir
 * @param {string} sidebarId
 * @param {string} label
 * @returns {SidebarNavItem | null}
 */
function docSidebarItem(docsPath, relDir, sidebarId, label) {
  if (!hasDocs(docsPath, relDir)) {
    return null;
  }
  return {
    type: 'docSidebar',
    sidebarId,
    position: 'left',
    label,
  };
}
 
/**
 * @template T
 * @param {Array<T | null>} items
 * @returns {T[]}
 */
function nonNull(items) {
  return /** @type {T[]} */ (items.filter((item) => item !== null));
}
 
const PUBLIC_DOCS_PATH = 'docs/govcon360-system-documentation/user-guide';
const CLIENT_DOCS_PATH = 'docs/client-documentation/user-guide';
const ADMIN_DOCS_PATH = 'docs/admin-documentation';
 
/**
 * @typedef {{
 *   title: string,
 *   tagline: string,
 *   url: string,
 *   docsPath: string,
 *   navbarTitle: string,
 *   navbarItems: import('@docusaurus/theme-common').NavbarItem[],
 *   footerLinks: import('@docusaurus/theme-common').FooterLinkItem[],
 * }} PortalConfig
 * @type {Record<'user' | 'client' | 'admin', PortalConfig>}
 */
const PORTAL_CONFIGS = {
  user: {
    title: 'GovCon360 Docs',
    tagline: 'GovCon360 Public Portal User Guides',
    url: 'https://docs.govcon360.com',
    docsPath: PUBLIC_DOCS_PATH,
    navbarTitle: 'GovCon360',
    navbarItems: nonNull([
      docSidebarItem(PUBLIC_DOCS_PATH, '.', 'userGuideSidebar', 'User Guide'),
    ]),
    footerLinks: [
      {
        title: 'GovCon360 Documentation',
        items: [{label: 'User Guide', to: '/'}],
      },
    ],
  },
 
  client: {
    title: 'GovCon360 Client Portal Docs',
    tagline: 'Client Portal User Guides and Workflows',
    url: 'https://client-docs.govcon360.com',
    docsPath: CLIENT_DOCS_PATH,
    navbarTitle: 'GovCon360',
    navbarItems: nonNull([
      docSidebarItem(CLIENT_DOCS_PATH, '.', 'userGuideSidebar', 'User Guide'),
    ]),
    footerLinks: [
      {
        title: 'Client Portal',
        items: [{label: 'User Guide', to: '/'}],
      },
    ],
  },
 
  admin: {
    title: 'GovCon360 Admin & Developer Docs',
    tagline: 'Internal Admin Guide, APIs, and System Architecture',
    url: 'https://admin-docs.govcon360.com',
    docsPath: ADMIN_DOCS_PATH,
    navbarTitle: 'GovCon360',
    navbarItems: nonNull([
      docSidebarItem(ADMIN_DOCS_PATH, 'admin-user-guide', 'adminGuideSidebar', 'Admin Guide'),
      docSidebarItem(ADMIN_DOCS_PATH, 'developer-docs/apis', 'apisSidebar', 'APIs'),
      docSidebarItem(ADMIN_DOCS_PATH, 'developer-docs/technical', 'technicalSidebar', 'Technical'),
    ]),
    footerLinks: [
      {
        title: 'Admin Documentation',
        items: [{label: 'Admin User Guide', to: '/'}],
      },
      {
        title: 'Developer Documentation',
        className: 'footer-developer-links',
        items: [
          {label: 'Admin Liferay API', to: '/developer-docs/apis/admin-api/liferay-api/'},
          {label: 'Admin Spring Boot API', to: '/developer-docs/apis/admin-api/springboot-api/'},
          {label: 'Client Liferay API', to: '/developer-docs/apis/client-api/liferay-api/'},
          {label: 'Technical Documentation', to: '/developer-docs/technical/'},
        ],
      },
    ],
  },
};
 
const active = PORTAL_CONFIGS[PORTAL];
 
/** @type {import('@docusaurus/types').Config} */
const config = {
  title: active.title,
  tagline: active.tagline,
  favicon: 'img/blue-growth-finance-badge.png',
 
  future: {
    v4: true,
  },
 
  url: active.url,
  baseUrl,
 
  organizationName: 'nirvanalogic',
  projectName: `govcon360-docs-${PORTAL}`,
 
  onBrokenLinks: 'warn',
 
  // Render ```mermaid code blocks as diagrams
  markdown: {
    mermaid: true,
    hooks: {
      onBrokenMarkdownImages: 'warn',
    },
  },
  themes: ['@docusaurus/theme-mermaid'],
  clientModules: fs.existsSync(path.resolve(__dirname, 'src/clientModules/mermaidElk.js'))
    ? [path.resolve(__dirname, 'src/clientModules/mermaidElk.js')]
    : [],
 
  i18n: {
    defaultLocale: 'en',
    locales: ['en'],
  },
 
  presets: [
    [
      'classic',
      /** @type {import('@docusaurus/preset-classic').Options} */
      ({
        docs: {
          path: active.docsPath,
          routeBasePath: '/',
          sidebarPath: './sidebars.js',
        },
        blog: false,
        pages: false,
        theme: {
          customCss: './src/css/custom.css',
        },
      }),
    ],
  ],
 
  themeConfig:
    /** @type {import('@docusaurus/preset-classic').ThemeConfig} */
    ({
      image: 'img/docusaurus-social-card.jpg',
      colorMode: {
        defaultMode: 'light',
        disableSwitch: true,
        respectPrefersColorScheme: false,
      },
      navbar: {
        title: active.navbarTitle,
        logo: {
          alt: `${active.navbarTitle} Logo`,
          src: 'GovCon360.png',
        },
        items: active.navbarItems,
      },
      footer: {
        style: 'dark',
        links: active.footerLinks,
        copyright: `<div class="govcon-footer-bottom"><div class="govcon-footer-brand"><img src="${baseUrl}GovCon360%20Symbol.png" alt="" /><span>© ${new Date().getFullYear()} GovCon360</span></div><span class="govcon-footer-powered">Powered by Nirvana Logic</span></div>`,
      },
      prism: {
        theme: prismThemes.github,
        darkTheme: prismThemes.dracula,
      },
      // Diagram options shared by every ```mermaid block.
      // `layout: 'elk'` routes arrows around boxes much more cleanly than the default layout. The ELK engine is
      // registered in src/theme/Mermaid/index.js; when it cannot be loaded, Mermaid falls back to its default layout.
      // Colours come from the %%{init}%% line the generator writes into each diagram, so they are not set here.
      mermaid: {
        options: {
          layout: 'elk',
          maxTextSize: 200000,
        },
      },
    }),
};
 
export default config;
