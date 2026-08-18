"""The safety model, against the policy that actually ships."""

from __future__ import annotations

import pytest

from cua.guardrails import PolicyViolation


class TestScope:
    def test_allowlisted_origin_and_path(self, guardrails):
        assert guardrails.check_url("http://127.0.0.1:8420/mbr/view?m=1").allowed

    def test_foreign_origin_is_refused(self, guardrails):
        decision = guardrails.check_url("http://evil.example.com/mbr/view")
        assert not decision.allowed and "allowlist" in decision.reason

    def test_same_origin_but_undeclared_path_is_refused(self, guardrails):
        assert not guardrails.check_url("http://127.0.0.1:8420/admin/users").allowed

    def test_control_endpoints_are_denied_even_though_the_origin_is_allowed(
            self, guardrails):
        """The fault-injection hook is part of the harness, not the surface."""
        decision = guardrails.check_url("http://127.0.0.1:8420/_control/fault")
        assert not decision.allowed and "denied pattern" in decision.reason

    def test_non_http_schemes_are_refused(self, guardrails):
        for url in ("data:text/html,<h1>x", "file:///etc/passwd",
                    "about:blank"):
            assert not guardrails.check_url(url).allowed

    def test_enforce_raises(self, guardrails):
        with pytest.raises(PolicyViolation):
            guardrails.enforce_url("http://evil.example.com/")

    def test_undeclared_action_is_refused(self, guardrails):
        assert not guardrails.check_action("upload_file").allowed
        assert guardrails.check_action("click").allowed


class TestRisk:
    def test_reads_and_navigation_are_safe(self, guardrails):
        assert guardrails.classify_risk(action="navigate") == "safe"
        assert guardrails.classify_risk(action="read") == "safe"

    def test_form_input_is_caution(self, guardrails):
        assert guardrails.classify_risk(action="fill",
                                        element_name="Nickname") == "caution"

    def test_commit_controls_are_irreversible(self, guardrails):
        assert guardrails.classify_risk(
            action="click", element_name="Post Sub-Account") == "irreversible"

    def test_surrounding_warning_text_also_marks_it_irreversible(self, guardrails):
        """The control is called 'Continue'; the screen says it cannot be undone."""
        assert guardrails.classify_risk(
            action="click", element_name="Continue",
            container_text="This action cannot be undone.") == "irreversible"

    def test_discovery_never_commits(self, guardrails):
        decision = guardrails.gate_risky_action("irreversible", phase="discovery")
        assert not decision.allowed and decision.requires_confirmation

    def test_replay_needs_approval_or_consent(self, guardrails):
        assert not guardrails.gate_risky_action("irreversible", phase="replay").allowed
        assert guardrails.gate_risky_action(
            "irreversible", phase="replay", artifact_approved=True).allowed
        assert guardrails.gate_risky_action(
            "irreversible", phase="replay", caller_consent=True).allowed


class TestDataHandling:
    def test_password_fields_are_recognised_by_role_and_by_name(self, guardrails):
        assert guardrails.is_secret_field(role="password")
        assert guardrails.is_secret_field(name="Password")
        assert guardrails.is_secret_field(label="Tax ID")
        assert not guardrails.is_secret_field(name="Member No. / Surname")

    def test_regulated_identifiers_are_redacted(self, guardrails):
        redacted = guardrails.redact("member ssn 123-45-6789 card 4111111111111111")
        assert "123-45-6789" not in redacted
        assert "4111111111111111" not in redacted
        assert "ssn-redacted" in redacted and "pan-redacted" in redacted

    def test_credentials_in_free_text_are_redacted(self, guardrails):
        assert "hunter2" not in guardrails.redact("password: hunter2")
        assert "abc.def" not in guardrails.redact("Authorization: Bearer abc.def")

    def test_secret_keys_are_masked_but_telemetry_survives(self, guardrails):
        """Regression: `input_tokens` matches /token/ but holds a count.

        Masking it destroyed the debuggability the evidence log exists for
        while protecting nothing.
        """
        out = guardrails.redact_obj({
            "password": "hunter2",
            "auth_token": "sk-live-123",
            "usage": {"input_tokens": 4211, "output_tokens": 87},
        })
        assert out["password"] == "«secret»"
        assert out["auth_token"] == "«secret»"
        assert out["usage"] == {"input_tokens": 4211, "output_tokens": 87}

    def test_redaction_recurses_through_structures(self, guardrails):
        out = guardrails.redact_obj({"rows": [{"note": "ssn 123-45-6789"}]})
        assert "123-45-6789" not in str(out)


class TestRegisteredSecrets:
    """A password is just a string — nothing about its key name or shape marks
    it. Once we learn a value is a credential, it must vanish from every write.
    """

    def test_registered_value_is_scrubbed_wherever_it_appears(self, guardrails):
        guardrails.register_secret("demo-pass")
        # in a tool-call argument, under an innocent key
        out = guardrails.redact_obj({"tool": "fill",
                                     "args": {"text": "demo-pass", "ref": "e2"}})
        assert out["args"]["text"] == "«secret»"
        # in prose the user wrote
        assert "demo-pass" not in guardrails.redact(
            "sign on with operator svc.agent and password demo-pass")

    def test_short_values_are_not_registered(self, guardrails):
        """Registering a 2-character value would redact half the log."""
        guardrails.register_secret("ab")
        assert guardrails.redact("about") == "about"

    def test_registration_does_not_disturb_other_text(self, guardrails):
        guardrails.register_secret("demo-pass")
        assert guardrails.redact("member 10001 balance") == "member 10001 balance"
