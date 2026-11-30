import { lazy, type ComponentType, type LazyExoticComponent } from 'react';
import { Gavel, Mail, ShieldCheck, type LucideIcon } from 'lucide-react';
import { HAS_CONTACT, HAS_LEGAL, HAS_PRIVACY } from '../components/site/deployConfig';

export interface SiteModalEntry {
  id: string;
  label: string;
  icon: LucideIcon;
  slot: 'before-license' | 'after-license';
  Component: ComponentType<{ onClose: () => void }> | LazyExoticComponent<ComponentType<{ onClose: () => void }>>;
}

const ContactModal = lazy(async () => ({ default: (await import('../components/site/ContactModal')).ContactModal }));
const PrivacyModal = lazy(async () => ({ default: (await import('../components/site/PrivacyModal')).PrivacyModal }));
const LegalModal = lazy(async () => ({ default: (await import('../components/site/LegalModal')).LegalModal }));

export const SITE_MODALS: readonly SiteModalEntry[] = [
  ...(HAS_CONTACT ? [{ id: 'contact', label: 'Contact', icon: Mail, slot: 'before-license' as const, Component: ContactModal }] : []),
  ...(HAS_PRIVACY ? [{ id: 'privacy', label: 'Privacy', icon: ShieldCheck, slot: 'after-license' as const, Component: PrivacyModal }] : []),
  ...(HAS_LEGAL ? [{ id: 'legal', label: 'Legal', icon: Gavel, slot: 'after-license' as const, Component: LegalModal }] : []),
];
