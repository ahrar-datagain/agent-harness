"""Which files are known by their name to hold secrets. A wrong yes leaves work behind, a wrong no lets a secret go."""

import pytest

from harness_core import secret_files
from harness_core.leak import builtins

HOLDS = """
.env .ENV .env.local .env.production.local .env-staging .envrc prod.env prod.env.local prod.env.sh
a.pem a.key a.p8 a.p12 a.pfx a.ppk a.jks a.keystore a.kdbx a.gpg a.ovpn pins.undo
id_rsa id_dsa id_ecdsa id_ecdsa_sk id_ed25519 id_ed25519_sk
.netrc _netrc .pgpass .my.cnf .npmrc .pypirc .htpasswd .dockercfg .git-credentials .vault-token
credentials credentials.json .credentials.json .claude.json auth.json oauth_creds.json
service_account.json gcp-service-account.json service-account-prod.json client_secret.json client_secret_1-a.apps.json
kubeconfig kubeconfig.yaml prod.kubeconfig secret.yaml secrets.yml secrets.prod.yaml secrets.toml
terraform.tfstate terraform.tfstate.1700000000.backup prod.tfvars
.env.backup backend.env.backup .env~ .env.bak.2 id_rsa.bak a.pem.old .netrc.orig kubeconfig.save
.env.example.local .env.example.bak .env.example~
"""
SHOWN = """
.env.example .env.sample .env.template .env.dist .env-example .env.local.example .envrc.example prod.env.sample
credentials.json.example secrets.example.yml prod.tfvars.example service-account-example.json
id_rsa.pub id_ed25519_sk.pub a.crt
secrets-plan.md .env-moved-to-the-vault.txt secrets.md kubeconfig-howto.md credentials.md client_secret.md service_account.py prod.env.md
prod.env.js vite.env.d.ts env.py environment.yml credentials.py auth.py auth-en.json auth.en.json secrets.py secrets.prod.ts key.py keys.md monkey package.json tokens.css
"""


@pytest.mark.parametrize("name", HOLDS.split())
def test_a_name_that_says_so(name: str) -> None:
    assert secret_files.by_name(name)


@pytest.mark.parametrize("name", SHOWN.split())
def test_templates_public_keys_and_texts_about_secrets_are_shown(name: str) -> None:
    assert not secret_files.by_name(name)


def test_a_file_that_the_leak_scan_knows_by_its_name_alone_is_known_here() -> None:
    """Its other names count only in one place, or mean something else than a secret."""
    for name in builtins._CREDENTIAL_NAMES:  # pyright: ignore[reportPrivateUsage]
        assert secret_files.by_name(name), name
