import { CONTACT_EMAIL, parseLink, parseText, RAW_SITE_CONFIG, REPOSITORY_URL, SITE_CONFIG } from '../../config/siteConfig';

interface RawDeployHost {
  name?: unknown;
  location?: unknown;
  privacyUrl?: unknown;
  legalName?: unknown;
  address?: unknown;
  phone?: unknown;
  url?: unknown;
}

interface RawDeployFields {
  host?: RawDeployHost;
  privacyUpdated?: unknown;
}

export interface DeployHost {
  name: string;
  location?: string;
  privacyUrl?: string;
  legalName?: string;
  address?: string;
  phone?: string;
  url?: string;
}

export interface DeployConfig {
  host?: DeployHost;
  privacyUpdated?: string;
  hasContact: boolean;
  hasPrivacy: boolean;
  hasLegal: boolean;
}

/** Hosting, privacy-notice, and modal visibility settings parsed from site.config.json. */
export function parseDeployConfig(
  rawInput: unknown,
  base: { contactEmail?: string; repositoryUrl?: string; author?: { name: string } } = SITE_CONFIG,
): DeployConfig {
  const raw = rawInput && typeof rawInput === 'object' ? (rawInput as RawDeployFields) : {};
  const hostName = parseText(raw.host?.name);
  const host = hostName
    ? {
        name: hostName,
        location: parseText(raw.host?.location),
        privacyUrl: parseLink(raw.host?.privacyUrl),
        legalName: parseText(raw.host?.legalName),
        address: parseText(raw.host?.address),
        phone: parseText(raw.host?.phone),
        url: parseLink(raw.host?.url),
      }
    : undefined;
  const privacyUpdated = parseText(raw.privacyUpdated);
  const hasContact = Boolean(base.contactEmail || base.repositoryUrl);
  const hasPrivacy = Boolean(base.contactEmail);
  const hasLegal = Boolean(base.author || host);
  return { host, privacyUpdated, hasContact, hasPrivacy, hasLegal };
}

export const DEPLOY_CONFIG = parseDeployConfig(RAW_SITE_CONFIG, {
  contactEmail: CONTACT_EMAIL,
  repositoryUrl: REPOSITORY_URL,
  author: SITE_CONFIG.author,
});

export const HOST = DEPLOY_CONFIG.host;
export const PRIVACY_UPDATED = DEPLOY_CONFIG.privacyUpdated;
export const HAS_CONTACT = DEPLOY_CONFIG.hasContact;
export const HAS_PRIVACY = DEPLOY_CONFIG.hasPrivacy;
export const HAS_LEGAL = DEPLOY_CONFIG.hasLegal;
