"""Secret rules: precise enough to block a changeset, never echoing the value."""
from __future__ import annotations

import pytest

from aiwiki.runtime import secrets

# Credential shapes only; each value is synthetic.
LEAKS = {
    "private_key": "-----BEGIN OPENSSH " + "PRIVATE KEY-----\nsynthetic\n-----END OPENSSH " + "PRIVATE KEY-----",
    "aws_access_key_id": "AKIA" + "ABCDEFGHIJKLMNOP",
    "aws_secret_access_key": "aws_secret_access_key = " + "a1B2" * 10,
    "github_token": "ghp_" + "A" * 36,
    "gitlab_token": "glpat-" + "x" * 20,
    "slack_token": "xox" + "b-1234567890-abcdef",
    "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/" + "0a1b2c3d-4e5f",
    "api_key": "sk-ant-" + "k" * 40,
    "google_api_key": "AIza" + "Z" * 35,
    "stripe_key": "sk_live_" + "9" * 24,
    "ai_wiki_token": "aiw_c_" + "t" * 32,
    "jwt": ".".join(["eyJ" + "a" * 16, "eyJ" + "b" * 16, "c" * 16]),
    "url_credentials": "postgres://svc:" + "S3cr3tPass@db.internal/app",
    "credential_assignment": '"PLUGIN_INTERNAL_' + 'SECRET": "' + "9f3a" * 16 + '"',
    "custom_key_assignment": "APP_SYNC_" + "KEY=" + "key_" + "aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC2eF5gH8jK1m",
    "authorization_bearer": "Authorization: Bearer " + "k9M2pQ7xR4wL8vN3bT6y",
}


@pytest.mark.parametrize("rule", sorted(LEAKS))
def test_each_rule_reports_its_line_and_redacts_the_value(rule: str) -> None:
    text = f"# Notes\n\nconfig {LEAKS[rule]} end\n"
    assert secrets.scan(text) == [(rule, 3)]
    redacted, count = secrets.redact(text)
    assert count == 1 and f"<redacted:{rule}>" in redacted
    assert LEAKS[rule] not in redacted and secrets.scan(redacted) == []


def test_prose_placeholders_and_templates_are_not_secrets() -> None:
    prose = (
        "The login flow reads token/UID; api_key 字段 is optional; see password reset.\n"
        "Example DSN: mysql://user:password@host/db or redis://svc:${REDIS_PASSWORD}@cache:6379.\n"
        "sk-learn, AKIA-style ids, https://example.com:8080/a@b and eyJ alone are fine.\n"
    )
    assert secrets.scan(prose) == []
    assert secrets.redact(prose) == (prose, 0)


@pytest.mark.parametrize("line", [
    '"JWT_' + 'SECRET": "' + "a1b2c3d4e5f6a7b8" + '",',
    "E2B_API_" + "KEY=" + "e2b_" + "0f1e2d3c4b5a69788796a5b4c3d2e1f0aa11bb22",
    "      apiKey: " + "Zx81" * 6,
    "CURSOR_AUTOMATIONS_API_" + "KEY = 'crsr_" + "77ab" * 15 + "'",
    "CLIENT_SEC" + "RET: " + "q7Lm2Xc9Vb4Nz8Pk3Rt6Ws1==",
    "DB_PASS" + "WORD=" + "Kq7=Zp2Lm9Xw4Rt8",  # an "=" inside the value
    "dev/web Sec" + "ret: HMAC_KEY=" + "Xk9mP2qL8vR4tY7wZz1a",  # an environment name, then the value
    # Near the public-id shapes below, still credentials.
    "PRD access " + "token: " + "Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8Qr9",
    "wiki pass" + "word: " + "Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8Qr9",
    "ai-wiki " + "token: " + "Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8Qr9",
    "docx tenantAccess" + "Token: " + "Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8Qr9",
    "ADJUST_API_" + "TOKEN=" + "abc123def456",
    "      appToken: '" + "Abc123def456" + "',",
    # Extended unambiguous credential-key stems.
    "SIGNING_" + "KEY=" + "a1b2c3d4e5f6a7b8",
    "webhook" + "Key: " + "Zx81" * 5,
    "DATA_ENCRYPTION_" + "KEY=" + "q7Lm2Xc9Vb4Nz8Pk3Rt6",
    "ENCRYPT_" + "KEY=" + "9f3a8b2c7d4e1f60a5b9c3d8e2f4a7b1",
    '"VENDOR_CREDENTIAL_' + 'KEY": "' + "9f3a8b2c7d4e1f60" * 4 + '"',
    "VAULT_MASTER_" + "KEY=" + "Kq7Zp2Lm9Xw4Rt8",
    "ADMIN_" + "KEY: " + "b4N9mK2pQ7xR5wL1",
    "SERVICE_" + "KEY=" + "m3P8vR2tY6wZ9aB4",
    "HMAC_" + "KEY=" + "Xk9mP2qL8vR4tY7wZz1a",
    # Dotted key prefixes still match when the final segment carries a credential stem.
    "config.s2s.api" + "Key: " + "Zx81" * 6,
    "a.b.signing_" + "key=" + "a1b2c3d4e5f6a7b8",
])
def test_a_bare_value_under_a_credential_key_is_a_secret_and_the_key_stays(line: str) -> None:
    redacted, count = secrets.redact(line)
    assert count == 1 and "<redacted:credential_assignment>" in redacted
    assert line.split("=")[0].split(":")[0].strip(' "') in redacted  # the key name stays readable
    assert secrets.scan(redacted) == []


@pytest.mark.parametrize("line", [
    "const token = process.env.API_TOKEN || ''",  # a code expression, not a literal
    "s2sApiKey: config.s2s.apiKey || '',",
    "TOKEN_SHA256=" + "ab12" * 16,  # a digest the key names as one
    "secret_id: 01a1349f8d9e7de89bde",
    "Observed raw provider tokens: 1234 across 13 calls",
    "api_key 字段 is optional; set API_KEY=${API_KEY} in .env",
    "password: changeme",
    "JWT_SECRET=true",
    "secret.foo: " + "Zx81" * 6,  # stem before a dot is not the final key segment
    # Public ids in their exact shape; frozen sources of the bundle held each of these lines.
    "> - PRD docx " + "token: " + "Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8Qr9",  # a Lark document
    "Wiki " + "token: " + "Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8Qr9",
    "      appToken: '" + "abc123def456" + "',",  # an Adjust app token
    '"scope": "dev/solvely-waio-next Sec' + 'ret: CS_IDENTITY_REQUEUE_MAX=2000 so the worker re-matches"',
])
def test_code_expressions_digests_ids_and_placeholders_are_not_secrets(line: str) -> None:
    assert secrets.scan(line) == []
    assert secrets.redact(line) == (line, 0)


def test_a_value_a_specific_rule_names_is_reported_once() -> None:
    line = 'GITHUB_TOKEN="ghp_' + "A" * 36 + '"'
    assert secrets.scan(line) == [("github_token", 1)]


def test_url_credentials_keep_scheme_and_host() -> None:
    assert secrets.redact(LEAKS["url_credentials"]) == (
        "postgres://<redacted:url_credentials>@db.internal/app", 1,
    )


@pytest.mark.parametrize("line", [
    "APP_SYNC_" + "KEY=" + "key_" + "aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC2eF5gH8jK1m",
    'export CUSTOM_SYNC_' + 'KEY="' + "k9M2pQ7xR4wL8vN3bT6yZ1cF5hJ0+==" + '"',
    "`DATA_BRIDGE_" + "KEY=" + "pQ7xR4wL8vN3bT6yZ1cF5hJ0k9M2`.",
    "`APP_SYNC_" + "KEY`: `" + "pQ7xR4wL8vN3bT6yZ1cF5hJ0k9M2`",
    "Set MY_GATEWAY_" + "KEY=" + "pQ7xR4wL8vN3bT6yZ1cF5hJ0k9M2.",
    '"INTERNAL_LEDGER_' + 'KEY": "' + "9f3a8b2c7d4e1f60a5b9c3d8e2f4a7b1" + '"',
    "UPPER_HEX_BRIDGE_" + "KEY=" + "9F3A8B2C7D4E1F60A5B9C3D8E2F4A7B1",
    "MY_FEATURE_KEY_BRIDGE_" + "KEY=" + "pQ7xR4wL8vN3bT6yZ1cF5hJ0k9M2",
])
def test_custom_uppercase_key_with_high_entropy_value_is_redacted(line: str) -> None:
    assert secrets.scan(line) == [("custom_key_assignment", 1)]
    redacted, count = secrets.redact(line)
    assert count == 1 and "<redacted:custom_key_assignment>" in redacted
    assert "_KEY" in redacted
    assert secrets.scan(redacted) == []


@pytest.mark.parametrize("line", [
    'const POSTHOG_KEY = "phc_' + 'aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC2eF5gH8jK1m"',
    'STRIPE_PUB_KEY="pk_live_' + 'aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC"',
    'STRIPE_TEST_KEY="pk_test_' + 'aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC"',
    'GB_CLIENT_KEY="sdk-' + 'aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC"',
    'SB_CLIENT_KEY="sb_publishable_' + 'aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC"',
    "BILLING_ENTRY_FEATURE_KEY=" + "aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC",
    "UI_STORAGE_KEY=" + "aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC",
    "BANNER_I18N_KEY=" + "aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC",
    "LOGIN_SNAPSHOT_KEY=" + "aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC",
    "CHECKOUT_FLOW_TRACKING_KEY=" + "aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC",
    "SSH_PUBLIC_KEY=" + "aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC",
    "STRIPE_PUBLISHABLE_KEY=" + "aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC",
    "TURNSTILE_SITE_KEY=" + "aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC",
    "USER_CACHE_KEY=" + "aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC",
    "REQUEST_IDEMPOTENCY_KEY=" + "aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC",
    'trackingKey: "' + 'aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC"',
    'clientKey: "' + 'sdk-aB3dE6gH9jK2mN5pQ8rS1"',
    "exp_key=" + "aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC",
    "KEY=" + "aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC",
    "CUSTOM_UI_KEY='web-feature-flag-rollout-v2-20261231'",
    "CUSTOM_CAMEL_KEY='OnboardingTrackedAssignmentFlag'",
    "CUSTOM_REPEAT_KEY='aB1aB1aB1aB1aB1aB1aB1aB1'",
    "CUSTOM_DIGITS_KEY='12345678901234567890123456789012'",
    "CUSTOM_HEXLETTERS_KEY='abcdefabcdefabcdefabcdefabcdefab'",
    "FILE_BUDGET_KEY = configs/budgets/budget-q4-plan.json",
    "DATA_BRIDGE_KEY=Ab3Cd6Ef9Gh2Ij5Kl8Mn1Op4Qr7.json",
    "MY_SYNC_KEY = process.env.MY_SYNC_KEY",
    "TENANT_BRIDGE_KEY=9f3a8b2c-7D4e-41F6-A5b9-c3D8e2F4a7B1",
    "DATA_BRIDGE_KEY=/var/lib/MyApp2026/CacheDir99/OutputBucket",
    "WRAPPER_KEY=INNER_SETTING_MAX=Ab3Cd6Ef9Gh2Ij5Kl8Mn1Op4",
    "CUSTOM_SYNC_KEY=test_Ab3Cd6Ef9Gh2Ij5Kl8Mn1Op4Qr7",
    "CUSTOM_SYNC_KEY=exampleKey1234567890AbCdEfGh",
    "CUSTOM_SYNC_KEY=invalid-Ab3Cd6Ef9Gh2Ij5Kl8Mn1Op4",
    "CUSTOM_SYNC_KEY=${CUSTOM_SYNC_KEY}",
])
def test_non_secret_custom_keys_public_prefixes_and_placeholders_pass(line: str) -> None:
    assert secrets.scan(line) == []
    assert secrets.redact(line) == (line, 0)


@pytest.mark.parametrize("line", [
    'curl -H "Authorization: Bearer ' + "k9M2pQ7xR4wL8vN3bT6y" + '" https://api.example.com/v1',
    '"Authorization": "Bearer ' + "key_aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC2eF5gH8jK1m" + '"',
    "authorization=Bearer " + "9f3a8b2c7d4e1f60a5b9c3d8e2f4a7b1",
    "`Authorization`: `Bearer " + "k9M2pQ7xR4wL8vN3bT6y`",
    "Send Authorization: Bearer " + "k9M2pQ7xR4wL8vN3bT6y.",
])
def test_authorization_bearer_high_entropy_token_is_redacted(line: str) -> None:
    assert secrets.scan(line) == [("authorization_bearer", 1)]
    redacted, count = secrets.redact(line)
    assert count == 1 and "Bearer <redacted:authorization_bearer>" in redacted
    assert secrets.scan(redacted) == []


@pytest.mark.parametrize("line", [
    'curl -H "Authorization: Bearer $APP_SYNC_KEY" https://example.com',
    "Authorization: Bearer ${API_TOKEN}",
    "Authorization: Bearer <token>",
    "Authorization: Bearer process.env.API_TOKEN",
    "Authorization: Bearer Ab3Cd6Ef9Gh2Ij5Kl8Mn.field",
    "Authorization: Bearer invalid-test-token-12345678",
    "Authorization: Bearer test_proxy_key_0123456789",
    "Authorization: Bearer testAb3Cd6Ef9Gh2Ij5Kl8Mn1",
    "Authorization: Bearer 9f3a8b2c-7D4e-41F6-A5b9-c3D8e2F4a7B1",
    "Authorization: Bearer phc_aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC",
    "Authorization: Bearer aB1aB1aB1aB1aB1aB1aB1",
    "Flag Bearer Ab3Cd6Ef9Gh2Ij5Kl8Mn1Op4Qr7",
])
def test_bearer_placeholders_templates_and_prose_are_not_secrets(line: str) -> None:
    assert secrets.scan(line) == []
    assert secrets.redact(line) == (line, 0)


def test_fallback_deduplication_disjoint_multi_secret_and_validator_count() -> None:
    # Specific rule beats custom_key_assignment and authorization_bearer.
    gh = "ghp_" + "A" * 36
    assert secrets.scan(f'APP_SYNC_KEY="{gh}"') == [("github_token", 1)]
    jwt_val = ".".join(["eyJ" + "a" * 16, "eyJ" + "b" * 16, "c" * 16])
    assert secrets.scan(f"Authorization: Bearer {jwt_val}") == [("jwt", 1)]

    # Earlier fallback (credential_assignment) beats later fallback (custom_key_assignment).
    cred_line = '"VENDOR_CREDENTIAL_' + 'KEY": "' + "9f3a8b2c7d4e1f60" * 4 + '"'
    assert secrets.scan(cred_line) == [("credential_assignment", 1)]
    nested = "dev/web Sec" + "ret: APP_SYNC_" + "KEY=" + "key_" + "aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC2eF5gH8jK1m"
    assert secrets.scan(nested) == [("credential_assignment", 1)]

    # Two disjoint secrets on one line are both reported and both redacted.
    v1 = "key_" + "aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC2eF5gH8jK1m"
    v2 = "k9M2pQ7xR4wL8vN3bT6y"
    both = f'APP_SYNC_KEY={v1} curl -H "Authorization: Bearer {v2}"'
    assert secrets.scan(both) == [("authorization_bearer", 1), ("custom_key_assignment", 1)]
    redacted, count = secrets.redact(both)
    assert count == 2 and v1 not in redacted and v2 not in redacted
    assert secrets.scan(redacted) == []

    # Rejected candidate on the same line must not inflate redaction count.
    mixed = f'POSTHOG_KEY="phc_aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC" APP_SYNC_KEY={v1}'
    redacted_m, count_m = secrets.redact(mixed)
    assert count_m == 1
    assert "phc_aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC" in redacted_m
    assert "<redacted:custom_key_assignment>" in redacted_m
    assert secrets.scan(redacted_m) == []


def test_slash_joined_secrets_trailing_period_idempotence_and_non_secret_prefix_recall() -> None:
    k1 = "k9M2pQ7xR4wL"
    k2 = "k9M2pQ7xR4wL8vN3bT6yZ1cF5hJ0"
    b1 = "pQ7xR4wL8vN3bT6yZ1cF"

    # Slash-joined secrets: earlier value span must not clobber the header/key prefix of a disjoint later secret.
    for line, expected_rules, hidden_values in [
        (
            f"APP_SYNC_KEY={k1}/Authorization: Bearer {b1}",
            [("authorization_bearer", 1), ("custom_key_assignment", 1)],
            (k1, b1),
        ),
        (
            f"API_KEY=foo12345/Authorization: Bearer {b1}",
            [("authorization_bearer", 1), ("credential_assignment", 1)],
            ("foo12345", b1),
        ),
        (
            f"API_KEY=foo12345/APP_SYNC_KEY: {k2}",
            [("credential_assignment", 1), ("custom_key_assignment", 1)],
            ("foo12345", k2),
        ),
    ]:
        assert secrets.scan(line) == expected_rules
        redacted, count = secrets.redact(line)
        assert count == 2
        for secret in hidden_values:
            assert secret not in redacted
        assert secrets.scan(redacted) == []
        assert secrets.redact(redacted) == (redacted, 0)

    # Trailing-period idempotence: redacting custom_key_assignment before '.' must not leave a scan() hit.
    for line, hidden_values in [
        (f"dev/web Secret: v2/APP_SYNC_KEY={k2}.", (k2,)),
        (f"api_key=abc123456789/APP_SYNC_KEY={k2}.", ("abc123456789", k2)),
    ]:
        redacted, count = secrets.redact(line)
        assert count >= 1
        for secret in hidden_values:
            assert secret not in redacted
        assert secrets.scan(redacted) == []
        assert secrets.redact(redacted) == (redacted, 0)

    # Overlapping specific rules stay pairwise-disjoint without corrupting surrounding text.
    gh = "ghp_" + "A" * 36
    url_gh = f"https://svc:{gh}@git.internal/repo"
    assert secrets.scan(url_gh) == [("github_token", 1)]
    redacted_u, count_u = secrets.redact(url_gh)
    assert count_u == 1 and redacted_u == "https://svc:<redacted:github_token>@git.internal/repo"
    assert secrets.scan(redacted_u) == []

    aws_gapi = "aws_secret_access_key = AIza" + "Z" * 35 + "1"
    assert secrets.scan(aws_gapi) == [("aws_secret_access_key", 1)]
    redacted_a, count_a = secrets.redact(aws_gapi)
    assert count_a == 1 and redacted_a == "<redacted:aws_secret_access_key>"
    assert secrets.scan(redacted_a) == []

    # Non-secret *_KEY prefix fails via lookahead without consuming a slash-joined real *_KEY secret.
    for prefix in ("FEATURE_KEY=rollout_v2", "BILLING_FEATURE_KEY=rollout_v2"):
        joined = f"{prefix}/APP_SYNC_KEY={k2}"
        assert secrets.scan(joined) == [("custom_key_assignment", 1)]
        redacted_j, count_j = secrets.redact(joined)
        assert count_j == 1
        assert redacted_j == f"{prefix}/APP_SYNC_KEY=<redacted:custom_key_assignment>"
        assert secrets.scan(redacted_j) == []

    # Rejected value runs resume at the trailing key segment so slash-joined dotted/colon keys are still caught.
    dotted_joined = "config.s2s.apiKey = aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC/a.b.signing_key = a1b2c3d4e5f6a7b8"
    assert secrets.scan(dotted_joined) == [("credential_assignment", 1)]
    redacted_d, count_d = secrets.redact(dotted_joined)
    assert count_d == 1 and "a1b2c3d4e5f6a7b8" not in redacted_d and secrets.scan(redacted_d) == []

    phc_joined = f"POSTHOG_KEY=phc_aB3dE6gH9jK2mN5pQ8rS1tU4/APP_SYNC_KEY: {k2}"
    assert secrets.scan(phc_joined) == [("custom_key_assignment", 1)]
    redacted_p, count_p = secrets.redact(phc_joined)
    assert count_p == 1 and k2 not in redacted_p and secrets.scan(redacted_p) == []


def test_secret_rules_run_in_linear_time_on_adversarial_inputs() -> None:
    import time

    adversarial = [
        "_" * 32768,
        "A_KEY" * 6000,
        "A" * 32768 + "_KEY",
        "Authorization: Bearer " + "a" * 32768 + ".x",
        "a1B2" * 8000,
        "hmac_key" * 4096,
        "admin_key" * 3640,
        "signing_key" * 2978,
        "signing_key" * 2978 + "=abc",
        "secret" * 5461,
        "token" * 6553,
        "a." * 16000,
        "a.secret." * 3500,
        "FEATURE_KEY_" * 2700,
        "A_FEATURE_KEY" * 2500,
        "A_KEY=/" * 4680 + ".x",
        "A_KEY=+" * 4680 + ".x",
        "A_KEY==" * 4680 + ".x",
        "A_KEY=a/" * 4096 + ".x",
        "hmac_key=1/" * 2978 + ".",
        "hmac_key=1/" * 11912 + ".",
        "hmackey=" * 4095 + "1.",
        "admin_key=1/" * 2730 + ".",
        "signing_key=1/" * 2340 + ".",
        "hmac_key=" * 3640,
        "hmac_key=a/" * 2978,
        "Authorization: Bearer " + "a/" * 16000 + ".x",
    ]
    for sample in adversarial:
        started = time.monotonic()
        assert secrets.scan(sample) == []
        assert secrets.redact(sample) == (sample, 0)
        assert time.monotonic() - started < 0.2

    # Dense multi-secret 32 KB input must also stay well under the 200 ms budget.
    dense = "a://b:ccc@d " * 2730
    started = time.monotonic()
    assert secrets.scan(dense) == [("url_credentials", 1)]
    redacted_dense, count_dense = secrets.redact(dense)
    assert count_dense == 2730 and secrets.scan(redacted_dense) == []
    assert time.monotonic() - started < 0.2
