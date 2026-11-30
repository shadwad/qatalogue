import React, { useState } from 'react';
import { Mail } from 'lucide-react';
import { CONTROL_BUTTON } from '../ui/Controls';
import { ContactModal } from './ContactModal';
import { ExternalLink, InfoModal, INFO_SECTION_TITLE, INFO_TEXT } from '../Modals/InfoModal';
import { AUTHOR } from '../../config/siteConfig';
import { HOST, PRIVACY_UPDATED } from './deployConfig';

/** Privacy notice dialog describing browser storage, server handling, hosting, and listed researcher data. */
export const PrivacyModal: React.FC<{ onClose: () => void }> = ({ onClose }) => {
  const [contactOpen, setContactOpen] = useState(false);
  return (
    <InfoModal title="Privacy" onClose={onClose}>
      <section>
        <h3 className={INFO_SECTION_TITLE}>In short</h3>
        <p className={INFO_TEXT}>
          No accounts, cookies, analytics or tracking, and nothing is loaded from other sites. Qatalogue keeps no record of
          who visits or what they search.
        </p>
      </section>
      <section>
        <h3 className={INFO_SECTION_TITLE}>In your browser</h3>
        <p className={INFO_TEXT}>
          Browser storage is used only for local UI state and is never sent anywhere: your light or dark theme preference,
          and—until you close the tab—whether you have seen the query prompt or dismissed a list notice.
        </p>
      </section>
      <section>
        <h3 className={INFO_SECTION_TITLE}>Searches and filters</h3>
        <p className={INFO_TEXT}>
          Your searches and filters go to Qatalogue's server to be answered there; semantic paper search also runs on the
          server rather than through an outside service. Requests are not logged or written to disk: responses and
          normalized query vectors are held temporarily in server memory so repeats are fast, then evicted or discarded.
          Active filters and queries are also encoded in the page address so shared links reproduce the same view.
        </p>
      </section>
      {HOST && (
      <section>
        <h3 className={INFO_SECTION_TITLE}>Hosting</h3>
        <p className={INFO_TEXT}>
          Qatalogue runs on a server rented from {HOST.name}{HOST.location && ` in ${HOST.location}`}. Your IP address reaches
          it, as it must for any site to answer you, but no log of visits is kept: neither addresses nor the pages requested,
          nor when. {HOST.name} provides the server and its network
          {HOST.privacyUrl ? <>, and <ExternalLink href={HOST.privacyUrl}>{HOST.name}'s privacy policy</ExternalLink> covers its part</> : ''}.
        </p>
      </section>
      )}
      <section>
        <h3 className={INFO_SECTION_TITLE}>Researchers listed</h3>
        <p className={INFO_TEXT}>
          Qatalogue shows researchers' names, ORCID iDs, affiliations, and publication counts from public bibliographic
          sources (OpenAlex, ROR, arXiv, Crossref, ORCID, INSPIRE-HEP, DataCite, and open-access CC-BY/CC0 APS records; see
          License for details). They are used solely to describe published research in the field—a legitimate interest in
          summarizing already-public scholarly records; nothing beyond that record is collected, and no automated decisions
          about individuals are made from it. Former or alternate surnames that do not match a researcher's displayed
          family name are excluded from search aliases. Records follow upstream updates at each data refresh. If you are
          listed and something is wrong, or you object to being listed (for example after a name change), contact us; we may
          first confirm that you are the person concerned. Records are corrected where they differ from the published paper,
          and if you object, your name and profile are suppressed from the site while your papers continue to count towards
          institutional and field totals.
        </p>
      </section>
      <section>
        <h3 className={INFO_SECTION_TITLE}>Links to other sites</h3>
        <p className={INFO_TEXT}>
          External links (such as OpenAlex, ORCID, ROR, GitHub, data sources, or a paper's publisher) are followed only if
          you click them, and those sites' own policies then apply.
        </p>
      </section>
      <section>
        <h3 className={INFO_SECTION_TITLE}>Who runs Qatalogue, and your rights</h3>
        <p className={INFO_TEXT}>
          {AUTHOR ? `Qatalogue is run by ${AUTHOR.name}, who is responsible for this notice.` : 'The operator of this site is responsible for this notice.'} A message to us is used only to reply, isn't
          shared, and is kept no longer than needed. Under data-protection laws such as the GDPR you may ask what information
          concerns you, have it corrected or erased, restrict its use or object to it: contact us. You may also complain to
          your data-protection authority.
        </p>
      </section>
      <div className="flex flex-wrap items-center justify-between gap-3 border-t border-outline pt-6">
        <button type="button" onClick={() => setContactOpen(true)} aria-haspopup="dialog" className={CONTROL_BUTTON}>
          <Mail className="h-3.5 w-3.5" aria-hidden="true" />
          Contact us
        </button>
        {PRIVACY_UPDATED && <p className={`${INFO_TEXT} text-xs`}>Last updated {PRIVACY_UPDATED}</p>}
      </div>
      {contactOpen && <ContactModal onClose={() => setContactOpen(false)} />}
    </InfoModal>
  );
};
