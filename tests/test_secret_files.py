"""Which files are known by their name to hold secrets. A wrong yes leaves work behind, a wrong no lets a secret go."""

import time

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
serviceAccountKey.json serviceAccountKey-prod.json shop-firebase-adminsdk-x1y2z-0a1b2c3d4e.json firebase-adminsdk-x-1.json
application_default_credentials.json credentials.tfrc.json .terraformrc terraform.rc .dev.vars local.settings.json
key.properties keystore.properties .s3cfg .boto wp-config.php private.asc htpasswd .secrets token.json sa-key.json gcp-key.json
.env.test .env.ci id_rsa~.bak wp-config.php~ a.pem.~1~
.env.backup backend.env.backup .env~ .env.bak.2 id_rsa.bak a.pem.old .netrc.orig kubeconfig.save
.env.example.local .env.example.bak .env.example~
prod.envrc .flaskenv env env.production oauth_client_secret.json secret passwd creds passwords
cred.txt dev_credentials.txt secrets.csv passwords.txt password.txt postgres_password.txt db-password.txt
.vault_pass vault-password.txt .vault-password userlist.txt wg0.conf rclone.conf
passwords.json creds.json api_credentials.json app-secrets.yaml my.passwords.toml credentials.prod.yml secrets.conf
auth_tokens.json oauth_tokens.yaml api_token.json access-tokens.json shop.refresh_token.txt idTokens.toml sessionToken.json
cookies.txt shop.example_cookies.txt cookies.json storageState.json admin.storage-state.json a.har .bash_history .psql_history
"""
SHOWN = """
.env.defaults .dev.vars.example local.settings.example.json wp-config-sample.php
release.asc KEYS.asc gradle.properties serviceAccountKeys.md tokens.json token.js local.settings.md .secretsrc
.env.example .env.sample .env.template .env.dist .env-example .env.local.example .envrc.example prod.env.sample
credentials.json.example secrets.example.yml prod.tfvars.example service-account-example.json
id_rsa.pub id_ed25519_sk.pub a.crt
secrets-plan.md .env-moved-to-the-vault.txt secrets.md kubeconfig-howto.md credentials.md client_secret.md service_account.py prod.env.md
dev_credentials.txt.example secrets.example.txt forgot_password.txt reset-password.txt password_reset.txt no-secrets-here.txt
cookies.md cookies.ts en.cookies.json state.json stats_history.csv history.json app.conf wg.md env.md env.example environment
passwords.example.json creds.json.sample secrets.example.conf token_refresh.json passwords.ts password.json
valid_tokens.json design.tokens.json auth_tokens.example.json auth_tokens.py author_tokens.md
prod.env.js vite.env.d.ts env.py environment.yml credentials.py auth.py auth-en.json auth.en.json secrets.py secrets.prod.ts key.py keys.md monkey package.json tokens.css
"""


@pytest.mark.parametrize("name", HOLDS.split())
def test_a_name_that_says_so(name: str) -> None:
    assert secret_files.by_name(name)


@pytest.mark.parametrize("name", SHOWN.split())
def test_templates_public_keys_and_texts_about_secrets_are_shown(name: str) -> None:
    assert not secret_files.by_name(name)


@pytest.mark.parametrize(
    "name", ["id_rsa\n", "\n.env", "a\nb.pem", "id_rsa ", "a\n.env.local"]
)
def test_a_line_break_hides_no_name(name: str) -> None:
    assert secret_files.by_name(name)
    assert secret_files.by_path(f"sub\n/{name}")


PLACES = """
.kube/config .aws/config home/me/.AWS/credentials .docker/config.json app/.docker/config.json .gnupg/pubring.kbx
.ssh/config .codex/config.toml sub/id_rsa /home/me/.kube/cache/a.json
"""


@pytest.mark.parametrize("path", PLACES.split())
def test_a_folder_that_says_so(path: str) -> None:
    assert secret_files.by_path(path)
    assert secret_files.by_path(f"{path}\n")


@pytest.mark.parametrize(
    "path",
    "config app/config.json docker/config.json .docker/a.yml kube/config aws/config id_rsa/a.py".split(),
)
def test_other_folders_say_nothing(path: str) -> None:
    assert not secret_files.by_path(path)


def test_a_very_long_name_takes_no_longer_than_it_has_to() -> None:
    began = time.process_time()
    for name in (
        ".1" * 100_000 + "x",
        "~" * 200_000 + "x",
        "id_rsa" + ".bak~" * 50_000,
    ):
        secret_files.by_name(name)
    assert time.process_time() - began < 1


def test_what_the_leak_scan_takes_for_an_example_is_one_here_too() -> None:
    for name in builtins._PRODUCT_EXAMPLES:  # pyright: ignore[reportPrivateUsage]
        assert not secret_files.by_name(name), name


def test_a_file_that_the_leak_scan_knows_by_its_name_alone_is_known_here() -> None:
    """Its other names count only in one place, or mean something else than a secret."""
    for name in builtins._CREDENTIAL_NAMES:  # pyright: ignore[reportPrivateUsage]
        assert secret_files.by_name(name), name
