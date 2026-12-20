from trusted_researcher.acquisition.interaction_discovery import (
    discover_interactions,
    interaction_discovery_payload,
)


def test_login_form_is_discovered_without_values_or_automatic_submission() -> None:
    forms = discover_interactions(
        b"""<html><body><form id="signin" action="/session" method="post">
        <label for="user">Email</label><input id="user" name="email" autocomplete="username" required value="must-not-leak">
        <label for="pass">Password</label><input id="pass" name="password" type="password" autocomplete="current-password">
        <input name="otp" aria-label="Verification code"><button type="submit">Sign in</button>
        </form></body></html>""",
        base_url="https://example.com/login",
    )
    assert len(forms) == 1
    form = forms[0]
    assert form.purpose == "login"
    assert form.action_url == "https://example.com/session"
    assert form.execution_policy == "requires_owner_authorization"
    assert set(form.risk_flags) >= {"credential_entry", "second_factor", "post_submission"}
    payload = interaction_discovery_payload(forms)
    assert payload["field_values_persisted"] is False
    assert "must-not-leak" not in repr(payload)
    assert form.suggested_steps[0]["environment_variable"] == "TR_FORM_EMAIL"


def test_get_search_form_is_a_safe_read_only_candidate_but_not_executed() -> None:
    forms = discover_interactions(
        """<form action="/search" method="get"><input type="search" name="q" placeholder="Search">
        <button>Search</button></form>""",
        base_url="https://docs.example.com/",
    )
    assert forms[0].purpose == "search"
    assert forms[0].execution_policy == "safe_read_only_candidate"
    assert forms[0].suggested_steps[-1]["action"] == "click"


def test_javascript_login_fields_without_form_are_still_discovered() -> None:
    forms = discover_interactions(
        """<main><input id="account"><input id="secret" type="password"><button>Log in</button></main>""",
        base_url="https://app.example.com/login",
    )
    assert forms[0].selector == "javascript_orphan_fields"
    assert forms[0].purpose == "login"
    assert forms[0].method == "javascript"


def test_external_sso_entry_link_is_discovered_before_the_remote_form() -> None:
    forms = discover_interactions(
        '<a class="signin" href="https://identity.example.net/oauth/start">Sign in with SSO</a>',
        base_url="https://app.example.com/",
    )
    assert forms[0].purpose == "login"
    assert forms[0].method == "navigation"
    assert forms[0].action_url == "https://identity.example.net/oauth/start"
    assert "cross_domain_identity_redirect" in forms[0].risk_flags
