"""Codex-specific delivery semantics behind the runtime interface."""
from __future__ import annotations

import os
import re
import subprocess
import time
from types import MappingProxyType
from uuid import UUID

from .records import WakeError
from .runtime_delivery import (
    RuntimeCapability, RuntimeObservation, RuntimeRecipient, RuntimeReconciliation,
    RuntimeSubmission, RuntimeTargetError,
)


def read_codex_thread(target):
    from .shared_app_server import SharedAppServerReader, locate_shared_endpoint
    endpoint = target['endpoint']
    if endpoint == 'unix://':
        endpoint = locate_shared_endpoint(codex_cmd=target['codex_cmd'])
    with SharedAppServerReader(endpoint) as reader:
        return reader.read_thread(target['thread_id'])


def submission_failure(reason, result, error):
    """Project subprocess evidence without retaining arbitrary output or argv."""
    def output_summary(value, *, inspect=False):
        value = value if isinstance(value, (str, bytes)) else ''
        sample = value[:4096]
        if isinstance(sample, bytes):
            sample = sample.decode('utf-8', errors='replace')
        hints = []
        if inspect:
            lowered = sample.lower()
            for phrase, hint in (
                ('thread not found', 'thread_not_found'),
                ('connection refused', 'connection_refused'),
                ('permission denied', 'permission_denied'),
                ('unauthorized', 'unauthorized'),
                ('unexpected argument', 'cli_usage_error'),
                ('timed out', 'timed_out'),
            ):
                if phrase in lowered:
                    hints.append(hint)
        return dict(length=len(value), length_unit='bytes' if isinstance(value, bytes) else 'characters',
                    truncated=len(value) > 4096, hints=hints, raw_output='withheld')
    source = result if result is not None else error
    return dict(version=1, reason=reason, exception_type=type(error).__name__,
                returncode=result.returncode if result is not None else None,
                stdout=output_summary(getattr(source, 'stdout', None)),
                stderr=output_summary(getattr(source, 'stderr', None), inspect=True))

class CodexRuntimeAdapter:
    def __init__(self, *, read_thread, request, run, project_failure, monotonic=None, busy_policy="wait"):
        self.busy_policy = busy_policy
        self._read_thread = read_thread
        self._request = request
        self._run = run
        self._project_failure = project_failure
        self._clock = monotonic or time.monotonic

    def resolve(self, target) -> RuntimeRecipient:
        if target.get("transport") != "native" or target.get("runtime", "codex") != "codex":
            raise RuntimeTargetError("unsupported", "unsupported_runtime_target")
        if not all(isinstance(target.get(key), str) and target[key]
                   for key in ("thread_id", "endpoint", "codex_cmd")):
            raise RuntimeTargetError("unavailable", "incomplete_runtime_target")
        return RuntimeRecipient("codex", target["thread_id"], MappingProxyType(dict(target)))

    def observe(self, recipient: RuntimeRecipient) -> RuntimeObservation:
        target = recipient.binding
        capabilities = {
            "submit": RuntimeCapability("supported", "native_queue_acceptance"),
            "reconcile": RuntimeCapability("supported", "exact_native_evidence"),
            "saved_resume": RuntimeCapability("supported", "explicit_same_thread_policy"),
            "busy_queue": RuntimeCapability("not_qualified", "dequeue_deadline_not_qualified"),
            "interrupt": RuntimeCapability("unsupported", "not_implemented_by_delivery_adapter"),
            "terminal_input": RuntimeCapability("unsupported", "not_this_delivery_method"),
            "receiver_acknowledgment": RuntimeCapability("not_qualified", "queue_is_not_receiver_ack"),
        }
        resumed = False
        try:
            thread = self._read_thread(target)
            if (thread.get("id") == recipient.session_id
                    and thread.get("status", {}).get("type") == "notLoaded"
                    and target.get("resume_policy") == "same_thread"):
                response = self._request(
                    target["endpoint"], target["codex_cmd"], "thread/resume",
                    {"threadId": recipient.session_id}, 10,
                )
                if response.get("thread", {}).get("id") != recipient.session_id:
                    raise WakeError("native resume returned a different thread")
                resumed = True
                thread = self._read_thread(target)
            if thread.get("id") != recipient.session_id:
                return RuntimeObservation("unavailable", "recipient_identity_changed", capabilities, resumed)
            state = thread.get("status", {}).get("type")
            if state == "idle":
                return RuntimeObservation("ready", "recipient_idle", capabilities, resumed)
            if state == "active":
                return RuntimeObservation("busy", "recipient_busy", capabilities, resumed)
            return RuntimeObservation("unavailable", "recipient_not_loaded_or_unknown", capabilities, resumed)
        except Exception:
            return RuntimeObservation("unavailable", "runtime_observation_unavailable", capabilities, resumed)

    def submit(self, recipient: RuntimeRecipient, prompt: str) -> RuntimeSubmission:
        if self.busy_policy != "wait":
            return RuntimeSubmission("not_sent", reason="busy_policy_unsupported", pre_io=True)
        target = recipient.binding
        env = dict(os.environ)
        for key in ("CODEX_THREAD_ID", "TMUX", "TMUX_PANE"):
            env.pop(key, None)
        result = None
        reason = "queue_command_exception"
        try:
            remote = ["--remote", target["endpoint"]] if target["endpoint"] != "unix://" else []
            result = self._run(
                [target["codex_cmd"], "queue", *remote, "--thread", recipient.session_id,
                 "--message", prompt],
                env=env, capture_output=True, text=True, timeout=30,
            )
            match = re.fullmatch(
                r"Queued message ([0-9a-f-]{36}) for thread "
                + re.escape(recipient.session_id) + r"\.\s*", result.stdout,
            )
            if result.returncode or match is None:
                reason = "queue_exit_nonzero" if result.returncode else "queue_acceptance_unconfirmed"
                raise WakeError("native queue did not confirm exact acceptance")
            reason = "queue_acceptance_unconfirmed"
            UUID(match[1])
            return RuntimeSubmission(
                "accepted", receipt_id=match[1], evidence_kind="native_queue_acceptance",
            )
        except Exception as exc:
            if isinstance(exc, subprocess.TimeoutExpired):
                reason = "queue_timeout"
            elif isinstance(exc, OSError):
                reason = "queue_os_error"
            return RuntimeSubmission(
                "uncertain", reason=reason, exception_type=type(exc).__name__,
                failure=self._project_failure(reason, result, exc),
            )

    def reconcile(self, recipient: RuntimeRecipient, prompt: str) -> RuntimeReconciliation:
        """Observe only this session and return receipt identities, never bodies."""
        target = recipient.binding
        deadline = self._clock() + 10

        def request(method, params):
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise WakeError("native reconciliation observation timed out")
            return self._request(target["endpoint"], target["codex_cmd"], method, params, remaining)

        def exact(items):
            return (isinstance(items, list) and len(items) == 1
                    and items[0].get("type") == "text" and items[0].get("text") == prompt)

        evidence = {}
        cursor = None
        for _ in range(10):
            page = request("thread/queue/list", dict(threadId=recipient.session_id, limit=100, cursor=cursor))
            for queued in page["data"]:
                if exact(queued["input"]):
                    identity = queued["clientUserMessageId"]
                    if identity in evidence and evidence[identity].get("queue_id") != queued["id"]:
                        return RuntimeReconciliation(None, "multiple_native_submissions")
                    evidence[identity] = dict(
                        source="native_queue", queue_id=queued["id"],
                        client_message_id=identity, execution="not_observed",
                    )
            cursor = page.get("nextCursor")
            if not cursor:
                break
        else:
            raise WakeError("native queue observation exceeded its page bound")
        for observation in range(2):
            thread = request("thread/read", dict(threadId=recipient.session_id, includeTurns=True))["thread"]
            if thread["id"] != recipient.session_id:
                raise WakeError("native evidence returned a different thread")
            for turn in thread["turns"]:
                for item in turn["items"]:
                    if item.get("type") == "userMessage" and exact(item.get("content")):
                        identity = item.get("clientId") or item["id"]
                        previous = evidence.get(identity, {})
                        if previous.get("source") == "native_turn" and (
                                previous["turn_id"] != turn["id"] or previous["user_message_id"] != item["id"]):
                            return RuntimeReconciliation(None, "multiple_native_submissions")
                        evidence[identity] = dict(
                            previous, source="native_turn", turn_id=turn["id"],
                            user_message_id=item["id"], client_message_id=identity,
                            execution="turn_" + turn["status"],
                        )
            if evidence or observation == 1:
                break
            # An idle client can drain the queue before its turn is visible.
            delay = 0.25
            if deadline - self._clock() <= delay:
                break
            time.sleep(delay)
        if len(evidence) != 1:
            return RuntimeReconciliation(
                None, "no_exact_native_evidence" if not evidence else "multiple_native_submissions",
            )
        return RuntimeReconciliation(next(iter(evidence.values())))
