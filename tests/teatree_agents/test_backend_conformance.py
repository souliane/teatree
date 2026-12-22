"""The API-key routes of the Pydantic AI lane answer one contract: the same turns, failures, tools and resume."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from django.test import TransactionTestCase
from pydantic_ai.models import override_allow_model_requests

from teatree.agents.harness import CLAUDE_SDK_CAPABILITIES
from tests.teatree_agents import backend_conformance as contract
from tests.teatree_agents.backend_conformance import CORE_BACKENDS


@pytest.mark.serves_in_process_mcp
class TestApiKeyRoutesConformToOneContract(TransactionTestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ, {"OPENAI_COMPATIBLE_API_KEY": contract.SYNTHETIC_KEY}))
        self.enterContext(override_allow_model_requests(allow_model_requests=True))
        contract.seat_the_run()

    def test_a_turn_succeeds_with_usage_and_a_priced_cost(self) -> None:
        for backend in CORE_BACKENDS:
            with self.subTest(backend=backend.name):
                contract.check_the_success_contract(backend)

    def test_every_failure_reads_the_same_on_each_route(self) -> None:
        for backend in CORE_BACKENDS:
            for status, failure, message in contract.FAILURES:
                with self.subTest(backend=backend.name, status=status):
                    contract.check_the_failure_contract(backend, status, failure, message)
            with self.subTest(backend=backend.name, status="context"):
                contract.check_a_full_context_is_the_same_failure_on_every_route(backend)

    def test_the_tools_and_mcp_tools_run_in_the_worker_and_a_denied_command_is_refused(self) -> None:
        for backend in CORE_BACKENDS:
            with self.subTest(backend=backend.name), TemporaryDirectory() as directory:
                contract.check_the_tool_turn_runs_in_the_worker(backend, Path(directory))
                contract.check_a_run_reaches_only_its_own_ticket_through_the_mcp_tools(backend, Path(directory))
                contract.check_every_run_reaches_the_one_shared_mcp_server(backend, Path(directory))
                contract.check_a_path_that_became_a_link_is_not_followed(backend, Path(directory))
                contract.check_a_denied_command_is_refused_before_it_runs(backend, Path(directory))
                contract.check_a_shell_command_runs_in_the_isolated_venue_and_is_never_started_here(
                    backend, Path(directory)
                )

    def test_a_conversation_resumes_from_its_thread(self) -> None:
        for backend in CORE_BACKENDS:
            with self.subTest(backend=backend.name):
                contract.check_a_conversation_resumes_from_its_thread(backend)

    def test_a_session_is_steerable_and_declares_its_capabilities(self) -> None:
        for backend in CORE_BACKENDS:
            with self.subTest(backend=backend.name):
                contract.check_a_session_is_steerable_and_follows_up(backend)
                contract.check_the_declared_capabilities(backend)

    def test_the_claude_sdk_lane_reads_every_failure_as_the_api_key_routes_do(self) -> None:
        for status, failure, message in contract.FAILURES:
            with self.subTest(status=status):
                contract.check_a_cli_lane_reads_each_failure_the_same_way(status, failure, message)
        contract.check_a_cli_lane_declares_the_child_it_spawns("claude_sdk", CLAUDE_SDK_CAPABILITIES)
