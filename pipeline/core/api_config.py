import logging
import os
from dotenv import load_dotenv

# Load .env file from the project root
load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), ".env"))

# A reserved example domain (RFC 2606), so a run that never set a contact address cannot point API operators at a real one.
PLACEHOLDER_EMAIL = "you@example.org"
_PLACEHOLDER_EMAILS = {PLACEHOLDER_EMAIL, "mail@example.info"}  # the second is the placeholder .env files copied before 0.2.0
_placeholder_warned = False


def is_placeholder_email(email: str | None) -> bool:
    """True when ``email`` is unset, not an address, or still a placeholder from .env.example."""
    email = (email or "").strip()
    return "@" not in email or email in _PLACEHOLDER_EMAILS


def get_email():
    """The contact address sent in User-Agent / mailto headers to the APIs. Warns once, and never fails, while it is
    unset or still a placeholder from .env.example."""
    global _placeholder_warned
    email = os.getenv("POLITE_POOL_EMAIL") or PLACEHOLDER_EMAIL
    if is_placeholder_email(email) and not _placeholder_warned:
        _placeholder_warned = True
        logging.getLogger("qatalogue.api_config").warning(
            "POLITE_POOL_EMAIL is not set to a real address in .env, so API requests carry the placeholder %s. Set "
            "one: OpenAlex, Crossref and the other providers use it to reach you before blocking a client.",
            email,
        )
    return email

def get_setting(name, default=""):
    """A setting from the environment or .env (loaded when this module is imported)."""
    return os.getenv(name, default)


def get_api_key(service):
    """
    Returns the API key for `service` if enabled, otherwise None.
    service can be 'openalex'.
    """
    env_map = {
        'openalex': ('OPENALEX_API_KEY_ENABLED', 'OPENALEX_API_KEY'),
    }
    
    if service not in env_map:
        return None
        
    enabled_key, key_key = env_map[service]
    
    # Check if enabled (treat 'true', '1', 'yes' as enabled)
    enabled = str(os.getenv(enabled_key, "false")).lower() in ('true', '1', 'yes')
    
    if enabled:
        return os.getenv(key_key)
    return None
