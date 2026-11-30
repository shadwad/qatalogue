import React, { useState } from 'react';
import { Mail } from 'lucide-react';
import { CONTROL_BUTTON } from '../ui/Controls';
import { ContactModal } from './ContactModal';
import { ExternalLink, InfoModal, INFO_SECTION_TITLE, INFO_TEXT } from '../Modals/InfoModal';
import { AUTHOR } from '../../config/siteConfig';
import { HAS_CONTACT, HOST } from './deployConfig';

/** Legal notice (mentions légales, LCEN art. 6) dialog. */
export const LegalModal: React.FC<{ onClose: () => void }> = ({ onClose }) => {
  const [contactOpen, setContactOpen] = useState(false);
  return (
    <InfoModal title="Legal notice" onClose={onClose}>
      {AUTHOR && (
      <section>
        <h3 className={INFO_SECTION_TITLE}>Publisher</h3>
        <p className={INFO_TEXT}>
          Qatalogue is a non-commercial site published by{' '}
          {AUTHOR.url ? <ExternalLink href={AUTHOR.url}>{AUTHOR.name}</ExternalLink> : AUTHOR.name}, a private individual,
          who is also its director of publication (directeur de la publication).
          {HAS_CONTACT && ' To reach the publisher, use the contact options below.'}
        </p>
      </section>
      )}
      {HOST && (
      <section>
        <h3 className={INFO_SECTION_TITLE}>Host</h3>
        <p className={INFO_TEXT}>
          {HOST.legalName ? `${HOST.legalName} (${HOST.name})` : HOST.name}
          {HOST.address && `, ${HOST.address}`}.
          {HOST.phone && <> Telephone <span className="whitespace-nowrap">{HOST.phone}</span>.</>}
          {HOST.url && <>{' '}<ExternalLink href={HOST.url}>{HOST.url.replace(/^https?:\/\/(www\.)?/, '').replace(/\/+$/, '')}</ExternalLink></>}
        </p>
      </section>
      )}
      <section>
        <h3 className={INFO_SECTION_TITLE}>Content and personal data</h3>
        <p className={INFO_TEXT}>
          What may be reused, and on what terms, is set out under License; how personal information is handled, and the
          rights of the researchers listed, under Privacy.
        </p>
      </section>
      {HAS_CONTACT && (
        <div className="border-t border-outline pt-6">
          <button type="button" onClick={() => setContactOpen(true)} aria-haspopup="dialog" className={CONTROL_BUTTON}>
            <Mail className="h-3.5 w-3.5" aria-hidden="true" />
            Contact us
          </button>
        </div>
      )}
      {contactOpen && <ContactModal onClose={() => setContactOpen(false)} />}
    </InfoModal>
  );
};
