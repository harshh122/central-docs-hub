import React from 'react';
import useBaseUrl from '@docusaurus/useBaseUrl';
import {useThemeConfig} from '@docusaurus/theme-common';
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

  return (
    <div className="navbar__brand">
      <div className="navbar__logo">
        <img
          className="navbar__logo-icon"
          src={useBaseUrl('/GovCon.png')}
          alt=""
          aria-hidden="true"
        />
        <img
          className="navbar__logo-wordmark"
          src={useBaseUrl('/GovCon360.png')}
          alt={alt}
        />
      </div>
    </div>
  );
}
