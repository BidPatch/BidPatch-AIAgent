import sqlite3
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from agent.api import ANALYSES_PATH, create_app
from agent.job_store import JobStore
from agent.worker import MAX_ATTEMPTS
from test_api import AUTH, REVISION, headers, wait_for_status, sample_revision


def submit(client, key="first"):
    return client.post(ANALYSES_PATH, json=REVISION, headers=headers(key)).headers["Location"]


class WorkerRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "jobs.sqlite3"
        self.model = Mock(return_value=sample_revision())

    def client(self, **opts):
        return TestClient(create_app(job_db=self.path, service_token="test-service-token", run_job=self.model, **opts))

    def test_failed_claim_is_recovered_and_duplicates_do_not_execute(self):
        original = JobStore.claim
        def interrupted(store, job_id):
            if claim.call_count == 1:
                raise sqlite3.OperationalError("temporary read failure")
            return original(store, job_id)
        with patch.object(JobStore, "claim", autospec=True, side_effect=interrupted) as claim, self.client() as client:
            location = submit(client)
            wait_for_status(client, location, "SUCCEEDED")
            self.assertEqual(location, submit(client))
            self.model.assert_called_once()

    def test_recover_beyond_all_three_immediate_saves(self):
        original = JobStore.succeed
        def interrupted(store, job_id, output):
            if save.call_count <= 3:
                raise sqlite3.OperationalError("disk temporarily busy")
            return original(store, job_id, output)
        with patch.object(JobStore, "succeed", autospec=True, side_effect=interrupted) as save, self.client() as client:
            location = submit(client)
            wait_for_status(client, location, "SUCCEEDED")
            self.assertEqual(location, submit(client))
            self.model.assert_called_once()

    def test_ambiguous_claim_commit_does_not_leave_a_running_job(self):
        original = JobStore.claim
        def interrupted(store, job_id):
            original(store, job_id)
            raise sqlite3.OperationalError("claim acknowledgement lost")
        with patch.object(JobStore, "claim", autospec=True, side_effect=interrupted), self.client() as client:
            location = submit(client)
            status = wait_for_status(client, location, "FAILED")
            self.assertEqual(status["failure"]["code"], "CLAIM_FAILED")
            self.assertTrue(status["failure"]["retryable"])
            self.model.assert_not_called()

    def test_lost_final_claim_acknowledgement_is_recovered_without_restart(self):
        original = JobStore.claim

        def interrupted(store, job_id):
            if claim.call_count < MAX_ATTEMPTS:
                raise sqlite3.OperationalError("temporary claim failure")
            payload = original(store, job_id)
            if claim.call_count == MAX_ATTEMPTS:
                raise sqlite3.OperationalError("claim acknowledgement lost")
            return payload

        with (
            patch("agent.worker.RECHECK_SECONDS", 0.01),
            patch.object(JobStore, "claim", autospec=True, side_effect=interrupted) as claim,
            self.client() as client,
        ):
            location = submit(client)
            failed = wait_for_status(client, location, "FAILED")
            self.assertEqual(failed["failure"]["code"], "CLAIM_FAILED")
            self.assertTrue(failed["failure"]["retryable"])
            self.assertEqual(claim.call_count, MAX_ATTEMPTS)
            self.model.assert_not_called()
            self.assertEqual(location, submit(client))
            wait_for_status(client, submit(client, "new-attempt"), "SUCCEEDED")
            self.model.assert_called_once()
            self.assertEqual(client.get(location, headers=AUTH).json(), failed)

    def test_failed_claim_write_is_checked_before_forgetting_recovery(self):
        original = JobStore.fail_incomplete

        def incomplete(store, job_id, failure, *, unclaimed):
            if write.call_count == 1:
                return  # A conditional update affected zero rows.
            if write.call_count == 2:
                raise sqlite3.OperationalError("temporary write failure")
            return original(store, job_id, failure, unclaimed=unclaimed)

        with (
            patch("agent.worker.RECHECK_SECONDS", 0.01),
            patch.object(JobStore, "claim", side_effect=sqlite3.OperationalError("claim failed")) as claim,
            patch.object(JobStore, "fail_incomplete", autospec=True, side_effect=incomplete) as write,
            self.client() as client,
        ):
            failed = wait_for_status(client, submit(client), "FAILED")
            self.assertTrue(failed["failure"]["retryable"])
            self.assertEqual(claim.call_count, MAX_ATTEMPTS)
            self.assertEqual(write.call_count, 3)
            self.model.assert_not_called()

    def test_final_claim_failure_leaves_a_terminal_result_intact(self):
        original = JobStore.claim

        def interrupted(store, job_id):
            if claim.call_count == MAX_ATTEMPTS:
                original(store, job_id)
                store.succeed(job_id, sample_revision().model_dump(mode="json"))
            raise sqlite3.OperationalError("claim failed")

        with (
            patch("agent.worker.RECHECK_SECONDS", 0.01),
            patch.object(JobStore, "claim", autospec=True, side_effect=interrupted) as claim,
            patch.object(JobStore, "fail_incomplete", autospec=True) as fail,
        ):
            with self.client() as client:
                completed = wait_for_status(client, submit(client), "SUCCEEDED")
                self.assertEqual(completed["result"], sample_revision().model_dump(mode="json"))
                self.model.assert_not_called()
            fail.assert_not_called()

    def test_retry_persisting_failure_preserves_the_original_failure(self):
        self.model.side_effect = ValueError("invalid output")
        original = JobStore.fail
        def interrupted(store, job_id, failure):
            if save.call_count == 1:
                raise sqlite3.OperationalError("locked")
            return original(store, job_id, failure)
        with patch.object(JobStore, "fail", autospec=True, side_effect=interrupted) as save, self.client() as client:
            status = wait_for_status(client, submit(client), "FAILED")
            self.assertEqual(status["failure"]["code"], "ANALYSIS_FAILED")
            self.assertEqual(save.call_count, 2)
            self.model.assert_called_once()

    def test_persistent_claim_or_result_failure_is_retryable(self):
        for target, code in [("claim", "CLAIM_FAILED"), ("_save_terminal", "RESULT_PERSISTENCE_FAILED")]:
            with self.subTest(target), self.client() as client:
                error_log = self.assertLogs("agent.worker", level="ERROR") if target == "_save_terminal" else self.assertNoLogs("agent.worker", level="ERROR")
                with patch.object(JobStore, target, side_effect=sqlite3.OperationalError("disk unavailable")), error_log:
                    location = submit(client, target)
                    status = wait_for_status(client, location, "FAILED")
                    self.assertTrue(status["failure"]["retryable"])
                    self.assertEqual(status["failure"]["code"], code)
                    self.assertEqual(location, submit(client, target))
                wait_for_status(client, submit(client, target + "-new"), "SUCCEEDED")
        self.assertEqual(self.model.call_count, 3)

    def test_timeout_does_not_overwrite_new_attempt_or_block_the_queue(self):
        release = Event()
        finished = Event()
        def slow(_request):
            if self.model.call_count == 1:
                release.wait(5)
                finished.set()
            return sample_revision()
        self.model.side_effect = slow
        self.addCleanup(release.set)
        with self.client(job_timeout_seconds=0.15) as client:
            location = submit(client)
            failed = wait_for_status(client, location, "FAILED")
            self.assertEqual(failed["failure"]["code"], "ANALYSIS_TIMEOUT")
            self.assertTrue(failed["failure"]["retryable"])
            self.assertEqual(location, submit(client))
            wait_for_status(client, submit(client, "new-key"), "SUCCEEDED")
            release.set()
            self.assertTrue(finished.wait(1))
            self.assertEqual(client.get(location, headers=AUTH).json(), failed)
            self.assertEqual(self.model.call_count, 2)
