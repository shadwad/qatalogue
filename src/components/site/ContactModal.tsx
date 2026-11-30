import React, { useState } from 'react';
import { Check, Copy, ExternalLink as ExternalIcon, Mail } from 'lucide-react';
import { Github } from '../../lib/icons';
import { CONTROL_BUTTON } from '../ui/Controls';
import { InfoModal, INFO_SECTION_TITLE, INFO_TEXT } from '../Modals/InfoModal';
import { CORRECTION_HREF, mailto } from '../../config/correctionLink';
import { CONTACT_EMAIL, ISSUES_URL } from '../../config/siteConfig';

/** Contact dialog for data corrections, site issues, privacy requests, and general inquiries. */
export const ContactModal: React.FC<{ onClose: () => void }> = ({ onClose }) => {
  const [copied, setCopied] = useState<'idle' | 'done' | 'failed'>('idle');
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(CONTACT_EMAIL ?? '');
      setCopied('done');
    } catch {
      setCopied('failed');
    }
  };
  return (
    <InfoModal title="Contact" onClose={onClose}>
      {CORRECTION_HREF && (
      <section>
        <h3 className={INFO_SECTION_TITLE}>Your record</h3>
        <p className={`${INFO_TEXT} mb-3`}>
          A wrong affiliation, missing papers, two records that are one person, or a former name?
        </p>
        <a href={CORRECTION_HREF} className={`${CONTROL_BUTTON} no-underline`}>
          <Mail className="h-3.5 w-3.5" aria-hidden="true" />
          Email a correction
        </a>
      </section>
      )}
      <section>
        <h3 className={INFO_SECTION_TITLE}>The site</h3>
        <p className={`${INFO_TEXT} mb-3`}>
          Found a bug or have a suggestion?{ISSUES_URL ? ' On GitHub, others can see it and add to it.' : ''}
        </p>
        <div className="flex flex-wrap items-center gap-3">
          {ISSUES_URL && (
            <a href={ISSUES_URL} target="_blank" rel="noopener noreferrer" className={`${CONTROL_BUTTON} no-underline`}>
              <Github className="h-3.5 w-3.5" aria-hidden="true" />
              Report on GitHub
              <ExternalIcon className="h-3 w-3 opacity-60" aria-hidden="true" />
              <span className="sr-only">(opens in a new tab)</span>
            </a>
          )}
          {mailto('Qatalogue: the site') && (
            <a href={mailto('Qatalogue: the site')} className={`${CONTROL_BUTTON} no-underline`}>
              <Mail className="h-3.5 w-3.5" aria-hidden="true" />
              Email us
            </a>
          )}
        </div>
      </section>
      {CONTACT_EMAIL && (
      <section>
        <h3 className={INFO_SECTION_TITLE}>Privacy</h3>
        <p className={`${INFO_TEXT} mb-3`}>
          A question about your personal data, or a request to be removed from the site, or to see, correct or restrict your data, or object to its use?
        </p>
        <a href={mailto('Privacy request')!} className={`${CONTROL_BUTTON} no-underline`}>
          <Mail className="h-3.5 w-3.5" aria-hidden="true" />
          Email about privacy
        </a>
      </section>
      )}
      {CONTACT_EMAIL && (
      <section>
        <h3 className={INFO_SECTION_TITLE}>Anything else</h3>
        <p className={`${INFO_TEXT} mb-3`}>Questions and collaborations:</p>
        <div className="flex flex-wrap items-center gap-3">
          <a href={mailto('Qatalogue')!} className="font-mono text-sm text-on-surface hover:text-primary hover:underline underline-offset-2">
            {CONTACT_EMAIL}
          </a>
          <button type="button" onClick={copy} className={CONTROL_BUTTON} aria-live="polite">
            {copied === 'done' ? <Check className="h-3.5 w-3.5" aria-hidden="true" /> : <Copy className="h-3.5 w-3.5" aria-hidden="true" />}
            {copied === 'done' ? 'Copied' : copied === 'failed' ? 'Copy the address above' : 'Copy address'}
          </button>
        </div>
      </section>
      )}
    </InfoModal>
  );
};
