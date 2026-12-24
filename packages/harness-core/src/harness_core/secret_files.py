"""The one list of file names that say that a file holds secrets. Text is searched by `credential_text`, and what does
not belong in a repository is the leak scan's own list."""

import re
from typing import Final

# Whole names and endings, never words in a name: `secrets-plan.md` and `kubeconfig-howto.md` only tell of such files.
_HOLDS: Final = re.compile(
    r"""
      \.env(\..+|[_-][^.]+)? | \.envrc | .+\.env
    | .+\.env\.(?!(.+\.)?([cm]?[jt]sx?|py|md|rst|html)$).+  # `prod.env.local`. `prod.env.js` is code.
    | .+\.(undo|pem|key|p8|p12|pfx|ppk|jks|keystore|kdbx|gpg|ovpn|tfstate|tfvars)
    | id_(rsa|dsa|(ecdsa|ed25519)(_sk)?)
    | [._]netrc | \.(pgpass|my\.cnf|npmrc|pypirc|htpasswd|dockercfg|git-credentials|vault-token)
    | \.?credentials(\.json)? | auth\.json | oauth_creds\.json | \.claude\.json | antigravity-oauth-token
    | (.+[._-])?service[_-]?account([._-].+)?\.json | client_secret([._-].+)?\.json
    | (.+\.)?kubeconfig(\.ya?ml)? | secrets?(\.[^.]+)?\.(ya?ml|json|toml|ini)
    """,
    re.I | re.X,
)
_OLDER: Final = re.compile(r"(\.(bak|backup|old|orig|save|\d+)|~)+$", re.I)
_TEMPLATE: Final = re.compile(
    r".+[._-](example|sample|template|tmpl|dist)(\.(ya?ml|json|toml|ini))?", re.I
)


def by_name(name: str) -> bool:
    """A template holds nothing yet. An older copy holds what the file held, and one of a template may be filled in."""
    if _TEMPLATE.fullmatch(name):
        return False
    return bool(_HOLDS.fullmatch(_OLDER.sub("", name)))
