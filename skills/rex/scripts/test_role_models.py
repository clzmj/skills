"""Tests for the provider-neutral role and model policy."""

import shutil
import tempfile
import tomllib
from dataclasses import replace
from decimal import Decimal
import unittest
from pathlib import Path

import render_roles
from role_models import (
    Policy,
    ResolutionError,
    evidence_changes,
    model_evidence,
    require_available,
    require_capabilities,
)

SCRIPTS = Path(__file__).resolve().parent


class ResolutionTests(unittest.TestCase):
    def setUp(self):
        self.policy = Policy()

    def test_all_role_tier_provider_combinations_resolve_and_render(self):
        expected = {
            "claude": {
                "mechanical": ("haiku", "low"),
                "default": ("sonnet", "medium"),
                "deep": ("opus", "high"),
            },
            "codex": {
                "mechanical": ("gpt-6-luna", "low"),
                "default": ("gpt-6.1-sol", "medium"),
                "deep": ("gpt-6.1-sol", "high"),
            },
        }
        for role in ("worker", "deep-worker", "mechanical-worker", "reviewer"):
            for tier in ("mechanical", "default", "deep"):
                for provider in ("claude", "codex"):
                    with self.subTest(role=role, tier=tier, provider=provider):
                        selection = self.policy.resolve(role, tier, provider)
                        self.assertEqual(selection.role, role)
                        self.assertEqual(selection.tier, tier)
                        self.assertEqual(selection.provider, provider)
                        self.assertTrue(selection.requested_model)
                        self.assertTrue(selection.requested_effort)
                        self.assertTrue(selection.mapping_digest)
                        self.assertTrue(selection.role_digest)
                        self.assertEqual(
                            (selection.requested_model, selection.requested_effort),
                            expected[provider][tier],
                        )
                        self.assertTrue(selection.is_alias)
                        self.assertIn(selection.agent_name, selection.agent_definition)
                        if provider == "codex":
                            rendered = tomllib.loads(
                                selection.agent_definition.split("\n", 1)[1]
                            )
                            allowed = {
                                "name",
                                "description",
                                "model",
                                "model_reasoning_effort",
                                "developer_instructions",
                                "features",
                            }
                            self.assertLessEqual(set(rendered), allowed)

    def test_aliases_resolve_to_explicit_requests(self):
        expected = {
            "mechanical": ("mechanical-worker", "mechanical"),
            "normal": ("worker", "default"),
            "hard": ("deep-worker", "deep"),
            "review": ("reviewer", "default"),
        }
        for alias, (role, tier) in expected.items():
            with self.subTest(alias=alias):
                resolved = self.policy.resolve(alias, None, "claude")
                self.assertEqual((resolved.role, resolved.tier), (role, tier))
        self.assertEqual(
            self.policy.resolve("worker", "normal", "claude").tier, "default"
        )
        self.assertEqual(
            self.policy.resolve("deep-worker", "hard", "codex").tier, "deep"
        )

    def test_rendered_provider_definitions_contain_requested_model_and_effort(self):
        for provider in ("claude", "codex"):
            for tier in ("mechanical", "default", "deep"):
                selection = self.policy.resolve("worker", tier, provider)
                self.assertIn(selection.requested_model, selection.agent_definition)
                self.assertIn(selection.requested_effort, selection.agent_definition)

    def test_reviewer_profiles_keep_role_01_and_role_02_distinct_and_read_only(self):
        no_command = self.policy.resolve(
            "reviewer", "default", "claude", profile="no-command-review"
        )
        constrained = self.policy.resolve(
            "reviewer", "default", "claude", profile="constrained-command-review"
        )
        self.assertEqual(
            set(no_command.required_capabilities),
            {"scoped-reads", "no-commands", "no-writes", "scoped-remote-effects"},
        )
        self.assertEqual(
            set(constrained.required_capabilities),
            {
                "scoped-reads",
                "constrained-commands",
                "no-writes",
                "scoped-remote-effects",
            },
        )
        self.assertNotEqual(no_command.agent_name, constrained.agent_name)
        self.assertIn("tools: Read, Grep, Glob", no_command.agent_definition)
        self.assertNotIn("Bash", no_command.agent_definition)
        self.assertIn("Bash", constrained.agent_definition)
        for provider in ("claude", "codex"):
            for tier in ("mechanical", "default", "deep"):
                for profile in ("no-command-review", "constrained-command-review"):
                    selection = self.policy.resolve(
                        "reviewer", tier, provider, profile=profile
                    )
                    self.assertIn("no-writes", selection.required_capabilities)
                    if provider == "codex":
                        self.assertIn("apps = false", selection.agent_definition)
                        self.assertIn("plugins = false", selection.agent_definition)
                        self.assertIn(
                            "request_permissions_tool = false",
                            selection.agent_definition,
                        )
                        if profile == "no-command-review":
                            self.assertIn(
                                "shell_tool = false", selection.agent_definition
                            )
                        else:
                            self.assertNotIn("shell_tool", selection.agent_definition)

    def test_invalid_mappings_profiles_and_unknown_work_fail_closed(self):
        with self.assertRaises(ResolutionError):
            self.policy.resolve("missing", "default", "claude")
        with self.assertRaises(ResolutionError):
            self.policy.resolve("worker", "missing", "claude")
        with self.assertRaises(ResolutionError):
            self.policy.resolve("worker", "default", "missing")
        with self.assertRaises(ResolutionError):
            self.policy.resolve(
                "worker", "default", "claude", profile="no-command-review"
            )
        with self.assertRaises(ResolutionError):
            self.policy.tier_for("unclassified")

    def test_bad_or_missing_config_mappings_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "config"
            shutil.copytree(self.policy.root, root)
            models = (root / "models.toml").read_text()
            broken = {
                "missing tier": models.replace(
                    "[providers.codex.tiers.deep]", "[providers.codex.tiers.unknown]"
                ),
                "missing model": models.replace('model = "haiku"', 'model = ""', 1),
                "invalid effort": models.replace(
                    'effort = "low"', 'effort = "huge"', 1
                ),
            }
            for name, text in broken.items():
                (root / "models.toml").write_text(text)
                with self.subTest(name=name), self.assertRaises(ResolutionError):
                    Policy(root)
            (root / "models.toml").unlink()
            with self.assertRaises((FileNotFoundError, ResolutionError)):
                Policy(root)

    def test_availability_requires_fresh_catalog_and_exact_model_effort(self):
        selection = self.policy.resolve("worker", "default", "claude")
        for catalog in (None, {}, {selection.requested_model: set()}):
            with self.subTest(catalog=catalog), self.assertRaises(ResolutionError):
                require_available(selection, catalog)
        require_available(
            selection, {selection.requested_model: {selection.requested_effort}}
        )


class EvidenceAndRoutingTests(unittest.TestCase):
    def test_evidence_leaves_unobserved_backend_unknown_and_records_native_observation(
        self,
    ):
        selection = Policy().resolve("worker", "default", "codex")
        unknown = model_evidence(selection)
        self.assertIsNone(unknown["backend_model"])
        self.assertIsNone(unknown["backend_version"])
        self.assertIn("backend_model", unknown["unknown_reasons"])
        observed = {
            "backend_model": "gpt-6.1",
            "backend_version": "2026-12-30",
            "effective_effort": "high",
            "client_build": "0.180.0",
            "server_build": "0.180.0",
            "server_connection": "serving-a",
        }
        known = model_evidence(selection, **observed)
        for field, value in observed.items():
            with self.subTest(field=field):
                self.assertIsNone(unknown[field])
                self.assertTrue(unknown["unknown_reasons"][field])
                self.assertEqual(known[field], value)
                self.assertNotIn(field, known["unknown_reasons"])
        self.assertEqual(known["requested_effort"], "medium")

    def test_changed_backend_invalidates_evidence_even_when_mapping_digest_matches(
        self,
    ):
        selection = Policy().resolve("worker", "default", "codex")
        previous = model_evidence(
            selection, backend_model="backend-a", backend_version="v1"
        )
        current = model_evidence(
            selection, backend_model="backend-b", backend_version="v2"
        )
        self.assertEqual(previous["mapping_digest"], current["mapping_digest"])
        self.assertEqual(
            evidence_changes(previous, current), ("backend_model", "backend_version")
        )
        self.assertEqual(
            evidence_changes(model_evidence(selection), model_evidence(selection)), ()
        )

    def test_changed_effort_and_client_server_observations_invalidate_evidence(self):
        selection = Policy().resolve("worker", "default", "codex")
        observed = {
            "effective_effort": "medium",
            "client_build": "0.180.0",
            "server_build": "0.180.0",
            "server_connection": "serving-a",
        }
        previous = model_evidence(selection, **observed)
        changes = {
            "effective_effort": "high",
            "client_build": "0.181.0",
            "server_build": "0.181.0",
            "server_connection": "serving-b",
        }
        for field, value in changes.items():
            with self.subTest(field=field):
                current = model_evidence(selection, **{**observed, field: value})
                self.assertEqual(
                    current["requested_effort"], previous["requested_effort"]
                )
                self.assertEqual(current["mapping_digest"], previous["mapping_digest"])
                self.assertEqual(current["role_digest"], previous["role_digest"])
                self.assertEqual(evidence_changes(previous, current), (field,))
        self.assertEqual(
            evidence_changes(previous, model_evidence(selection, **observed)), ()
        )

    def test_changed_mapping_and_role_digests_invalidate_evidence(self):
        selection = Policy().resolve("worker", "default", "codex")
        previous = model_evidence(selection)
        for field in ("mapping_digest", "role_digest"):
            with self.subTest(field=field):
                changed = replace(
                    selection, **{field: getattr(selection, field) + "-changed"}
                )
                self.assertEqual(
                    evidence_changes(previous, model_evidence(changed)), (field,)
                )

    def test_capability_gate_requires_every_declared_control(self):
        selection = Policy().resolve("reviewer", "default", "codex")
        with self.assertRaises(ResolutionError):
            require_capabilities(selection, {"scoped-reads", "no-writes"})
        require_capabilities(selection, selection.required_capabilities)
        implementation = Policy().resolve("worker", "default", "codex")
        with self.assertRaises(ResolutionError):
            require_capabilities(implementation, {"scoped-writes", "protected-config"})

    def test_new_work_routing_uses_default_and_deep_tiers(self):
        policy = Policy()
        for work in ("ordinary", "routine-review"):
            self.assertEqual(policy.tier_for(work), "default")
        for work in ("hard-design", "hard-debugging"):
            self.assertEqual(policy.tier_for(work), "deep")
        for work in (
            "first-db-review",
            "first-money-review",
            "first-fiscal-review",
            "first-concurrency-review",
        ):
            with self.subTest(work=work):
                self.assertEqual(policy.tier_for(work), "deep")

    def test_question_answerer_policy_remains_independently_pinned(self):
        # These budgets are intentionally independent of the new provider tier table.
        import question_model
        import question_answerers

        configs = question_answerers.load_models(SCRIPTS / "question_models.toml")
        self.assertEqual(
            set(configs),
            {
                question_model.Model.HAIKU,
                question_model.Model.SONNET,
                question_model.Model.GPT_LUNA,
                question_model.Model.GPT_SOL,
            },
        )
        self.assertEqual(configs[question_model.Model.HAIKU].model, "haiku")
        self.assertEqual(configs[question_model.Model.SONNET].model, "sonnet")
        for model in (question_model.Model.GPT_LUNA, question_model.Model.GPT_SOL):
            with self.subTest(model=model):
                self.assertFalse(configs[model].enabled)
                self.assertFalse(configs[model].bounded)
                self.assertIsNone(configs[model].bounds)
        self.assertEqual(
            question_answerers.CLAUDE_MAX_BUDGET_USD,
            {
                question_model.Model.HAIKU: Decimal("0.02"),
                question_model.Model.SONNET: Decimal("0.15"),
            },
        )

    def test_legacy_claude_entry_points_keep_exact_model_and_effort_requests(self):
        expected = {
            "mechanical": ("mechanical", "haiku", "low"),
            "normal": ("default", "sonnet", "medium"),
            "hard": ("deep", "opus", "high"),
            "review": ("deep", "opus", "high"),
        }
        policy = Policy()
        for role, request in expected.items():
            selection = policy.legacy_claude(role)
            with self.subTest(role=role):
                self.assertEqual(
                    (
                        selection.tier,
                        selection.requested_model,
                        selection.requested_effort,
                    ),
                    request,
                )


class RenderingTests(unittest.TestCase):
    def test_checked_in_surfaces_match_generator(self):
        render_roles.generate(Policy(), check=True)

    def test_unowned_collision_is_preserved_and_required_definition_refuses_it(self):
        policy = Policy()
        expected = render_roles.renderings(policy)
        relative, content = next(
            (path, text) for path, text in expected.items() if path.suffix == ".md"
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / relative
            target.parent.mkdir(parents=True)
            # A copied marker in the body is not an ownership declaration.
            original = "user-owned definition\n" + render_roles.MARKER + "\n"
            target.write_text(original)
            with self.assertRaises(ResolutionError):
                render_roles.generate(policy, root, check=False)
            self.assertEqual(target.read_text(), original)
            with self.assertRaises(ResolutionError):
                render_roles.require_definition(target, content)

    def test_missing_or_stale_required_definition_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "agent.toml"
            with self.assertRaises(ResolutionError):
                render_roles.require_definition(target, "expected")
            target.write_text("stale")
            with self.assertRaises(ResolutionError):
                render_roles.require_definition(target, "expected")
            target.write_text("expected")
            render_roles.require_definition(target, "expected")


if __name__ == "__main__":
    unittest.main()
