import React from 'react';
import useBaseUrl from '@docusaurus/useBaseUrl';
import {useThemeConfig} from '@docusaurus/theme-common';
import ThemedImage from '@theme/ThemedImage';
import useDocusaurusContext from '@docusaurus/useDocusaurusContext';

export default function NavbarLogo() {
  const {
    siteConfig: {title},
  } = useDocusaurusContext();
  const {
    navbar: {title: navbarTitle, logo},
  } = useThemeConfig();

  const fallbackAlt = navbarTitle ? '' : title;
  const alt = logo?.alt ?? fallbackAlt;
  const logoSrc = useBaseUrl(logo?.src || '/');
  const logoSrcDark = useBaseUrl(logo?.srcDark || logo?.src || '/');

  return (
    <div className="navbar__brand">
      {logo && (
        <div className="navbar__logo">
          <ThemedImage
            className={logo.className}
            sources={{
              light: logoSrc,
              dark: logoSrcDark,
            }}
            height={logo.height}
            width={logo.width}
            alt={alt}
            style={logo.style}
          />
        </div>
      )}
      {navbarTitle != null && (
        <b className="navbar__title text--truncate">{navbarTitle}</b>
      )}
    </div>
  );
}
