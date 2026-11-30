import assert from 'node:assert/strict';
import test from 'node:test';
import { parseSiteConfig } from '../../src/config/siteConfig';
import { SITE_MODALS } from '../../src/config/siteExtras';
import { ContactModal } from '../../src/components/site/ContactModal';
import { LegalModal } from '../../src/components/site/LegalModal';
import { PrivacyModal } from '../../src/components/site/PrivacyModal';
import { parseDeployConfig } from '../../src/components/site/deployConfig';

test('with empty config nothing about a host, contact, privacy or legal page is set', () => {
  const base = parseSiteConfig(undefined);
  const deploy = parseDeployConfig(undefined, base);
  assert.equal(deploy.host, undefined);
  assert.equal(deploy.privacyUpdated, undefined);
  assert.deepEqual([deploy.hasContact, deploy.hasPrivacy, deploy.hasLegal], [false, false, false]);
});

test('a full deploy configuration is read as written', () => {
  const raw = {
    author: { name: 'A. Person', url: 'https://orcid.org/0000-0000-0000-0000' },
    copyrightYear: 2026,
    contactEmail: 'contact@example.org',
    repositoryUrl: 'https://github.com/example/qatalogue/',
    host: {
      name: 'Host',
      location: 'Nowhere',
      privacyUrl: 'https://host.example/privacy',
      legalName: 'Host Ltd',
      address: '1 Road',
      phone: '1',
      url: 'https://host.example',
    },
    privacyUpdated: '1 January 2026',
  };
  const base = parseSiteConfig(raw);
  const deploy = parseDeployConfig(raw, base);
  assert.equal(deploy.host?.name, 'Host');
  assert.equal(deploy.host?.legalName, 'Host Ltd');
  assert.equal(deploy.privacyUpdated, '1 January 2026');
  assert.deepEqual([deploy.hasContact, deploy.hasPrivacy, deploy.hasLegal], [true, true, true]);
});

test('unsafe host URLs are stripped and a host without a name is ignored', () => {
  const base = parseSiteConfig({ repositoryUrl: 'https://github.com/example/q' });
  const badUrls = parseDeployConfig({ host: { name: 'H', url: 'data:text/html,x', privacyUrl: '//evil' } }, base);
  assert.equal(badUrls.host?.url, undefined);
  assert.equal(badUrls.host?.privacyUrl, undefined);

  const nameless = parseDeployConfig({ host: { address: 'somewhere' } }, parseSiteConfig(undefined));
  assert.equal(nameless.host, undefined);
  assert.deepEqual([badUrls.hasContact, badUrls.hasPrivacy, badUrls.hasLegal], [true, false, true]);
});

test('deploy modal components and SITE_MODALS entries are well-formed', () => {
  assert.equal(typeof ContactModal, 'function');
  assert.equal(typeof PrivacyModal, 'function');
  assert.equal(typeof LegalModal, 'function');
  for (const entry of SITE_MODALS) {
    assert.ok(entry.id);
    assert.ok(entry.label);
    assert.ok(entry.slot === 'before-license' || entry.slot === 'after-license');
    assert.ok(entry.icon);
    assert.ok(entry.Component);
  }
});
