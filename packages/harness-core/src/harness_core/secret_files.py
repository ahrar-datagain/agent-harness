"""The one list of file names that say that a file holds secrets. Text is searched by `credential_text`, and what does
not belong in a repository is the leak scan's own list."""

import re
from typing import Final

from harness_core.leak.builtins import path_classes

# Whole names and endings, never words in a name: `secrets-plan.md` and `kubeconfig-howto.md` only tell of such files.
_HOLDS: Final = re.compile(
    r"""
      \.env(\..+|[_-][^.]+)? | .*\.envrc | .+\.env | \.dev\.vars | \.flaskenv
    | env(\.(local|dev|development|test|qa|staging|prod|production))?
    | .+\.env\.(?!(.+\.)?([cm]?[jt]sx?|py|md|rst|html)$).+  # `prod.env.local`. `prod.env.js` is code.
    | .+\.(undo|pem|key|p8|p12|pfx|ppk|jks|keystore|kdbx|gpg|ovpn|tfstate|tfvars)
    | private\.asc  # Public keys and signatures have this ending too.
    | id_(rsa|dsa|(ecdsa|ed25519)(_sk)?)
    | [._]netrc | \.?htpasswd | \.(pgpass|my\.cnf|npmrc|pypirc|dockercfg|git-credentials|vault-token|s3cfg|boto|secrets)
    | \.terraformrc | terraform\.rc | wp-config\.php | (key|keystore)\.properties
    | \.?credentials(\.json)? | credentials\.tfrc\.json
    | auth\.json | oauth_creds\.json | \.claude\.json | antigravity-oauth-token
    | token\.json | (.+[._-])?(auth|oauth2?|api|access|refresh|session|bearer|id|csrf|jwt|login)[._-]?tokens?
        \.(txt|csv|tsv|ya?ml|json|toml|ini|conf|cfg|properties|xml)  # `tokens.json` alone can be of a design.
    | (sa|gcp)-key\.json | local\.settings\.json
    | (.+[._-])?service[_-]?account([_-]?key)?([._-].+)?\.json | (.+[._-])?firebase-adminsdk([._-].+)?\.json
    | (.+[._-])?client_secret([._-].+)?\.json
    | passwords? | passwd | creds? | secrets?
    | (.+[._-])?(passwords|passwd|creds?|credentials?|secrets?)(\.[^.]+)?\.(txt|csv|tsv|ya?ml|json|toml|ini|conf|cfg|properties|xml)
    | ((db|database|postgres|postgresql|pg|mysql|mariadb|redis|root|admin|user|vault)[._-])?password\.(txt|csv|tsv)
    | \.?vault[_-]pass(word)?(\.txt)? | userlist\.txt  # That one is of pgbouncer.
    | wg\d+\.conf | rclone\.conf
    # What a browser or a shell keeps: who is signed in, and what somebody typed.
    | (.+[._-])?cookies\.txt | cookies\.json | (.+[._-])?storage[_-]?state\.json | .+\.har | \.\w+_history
    | (.+\.)?kubeconfig(\.ya?ml)?
    """,
    re.I | re.X | re.S,
)
_OLDER: Final = frozenset(("bak", "backup", "old", "orig", "save"))
_TEMPLATE: Final = re.compile(
    r"[._-](example|sample|template|tmpl|dist)(?=(\.(ya?ml|json|toml|ini|conf|cfg|txt))?\Z)",
    re.I,
)
# Names that say nothing by themselves, in a folder that does. The leak scan knows the others.
_PLACE: Final = re.compile(r"(.*/)?(\.gnupg/.+|\.docker/config\.json)", re.I | re.S)


def _first(name: str) -> str:
    """What an older copy was called before somebody put it aside: `id_rsa.bak.2~` was `id_rsa`."""
    parts = name.split(".")
    while len(parts) > 1:
        last = parts[-1].strip("~").lower()
        if last not in _OLDER and not last.isdecimal():
            break
        parts.pop()
    return ".".join(parts).rstrip("~")


def by_name(name: str) -> bool:
    """A template holds nothing yet. An older copy holds what the file held, and one of a template may be filled in."""
    name = name.strip()
    if without_template(name) != name or name.lower() == ".env.defaults":
        return False
    return bool(_HOLDS.fullmatch(_first(name)))


def without_template(name: str) -> str:
    """What a template is one of: `secrets.example.yaml` is one of `secrets.yaml`. Any other name stays as it is."""
    return _TEMPLATE.sub("", name) or name


def by_path(path: str) -> bool:
    """The same for a file with its folders. `config` is a name for anything, but not in `.kube`."""
    path = path.strip()
    if by_name(path.rpartition("/")[2]):
        return True
    return "file.credential_location" in path_classes(path) or bool(
        _PLACE.fullmatch(path)
    )
