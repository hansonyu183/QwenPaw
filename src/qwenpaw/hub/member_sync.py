# -*- coding: utf-8 -*-
"""One current delivery receipt per agent, independent of the usage ledger."""

import time
from uuid import uuid4

import httpx
from fastapi import HTTPException

from .models import RuntimeState
from .capabilities import assignments, resource_digest


class MemberSync:
    def __init__(self, catalog, service, operations, runtime_url):
        self.runtime_url = runtime_url
        self.catalog = catalog
        self.store = catalog.store
        self.vault = catalog.vault
        self.service = service
        self.operations = operations

    def audit(self, db, actor, action, key, detail, outcome="success"):
        self.operations.record(
            db=db,
            actor_user_id=actor.user_id,
            actor_username=actor.username,
            action=action,
            resource_type=action.split(".")[0],
            resource_id=key,
            detail=detail,
            outcome=outcome,
        )

    @staticmethod
    def stage(db, agents):
        receipts = {runtime_id: uuid4().hex for runtime_id in agents}
        db.executemany(
            "INSERT OR REPLACE INTO hub_agent_sync VALUES (?,?,'pending',NULL)",
            receipts.items(),
        )
        return receipts

    def runtime_client(self, record):
        token = self.vault.get_runtime_secret(
            tenant_id=record.tenant_id,
            runtime_id=record.runtime_id,
            name="QWENPAW_RUNTIME_INTERNAL_TOKEN",
        )
        return httpx.Client(
            # The proxy URL may include an empty query. HTTPX joins a
            # relative path after the question mark unless it is removed.
            base_url=self.runtime_url(
                record,
                scheme="http",
                path="/api/",
            ).copy_with(query=None),
            headers={"X-QwenPaw-Runtime-Token": token},
            trust_env=False,
        )

    def verify(self, record, receipt, *, wait, previous=None):
        deadline = time.monotonic() + 60
        with self.runtime_client(record) as client:
            if previous:
                client.patch(
                    "tools/assignments",
                    json={"previous": previous, "receipt": receipt},
                    timeout=60,
                ).raise_for_status()
            while True:
                response = client.get("healthz")
                if response.status_code != 503:
                    break
                if not wait:
                    return False
                if time.monotonic() >= deadline:
                    raise TimeoutError
                time.sleep(0.2)
            response.raise_for_status()
            health = response.json()
            if (
                health.get("receipt") != receipt
                or "default" not in health["agents_loaded"]
            ):
                raise ValueError
            actual = client.get("tools/assignments").raise_for_status().json()
            models = client.get("models/hub-status").raise_for_status().json()
            with self.store.connect() as db:
                db.execute("BEGIN")
                policy = self.store.agent_policy(
                    db,
                    record.owner_user_id,
                    record.runtime_id,
                )
                resources = assignments(db, record.runtime_id)
                expected, default = self.catalog.member_models(
                    self.catalog.directory(db),
                    record.owner_user_id,
                    policy,
                )
            if (
                set(models["model_ids"]) != expected.keys()
                or models["default_model_id"] != default
            ):
                raise ValueError("Runtime model catalog mismatch")
            for key, item in resources.items():
                if key.startswith("channel/"):
                    live = actual[key]
                    enabled = key == "channel/console" or (
                        item["enabled"] and live["account_enabled"]
                    )
                    if not dict(item, enabled=enabled).items() <= live.items():
                        raise ValueError("Channel settings mismatch")
                elif actual.get(key) != resource_digest(
                    key.split("/", 1)[0],
                    item,
                ):
                    raise ValueError("Template resources mismatch")
            return True

    def finish(self, actor, action, runtime_id, receipt, status, reason):
        with self.store.connect() as db:
            if not db.execute(
                "UPDATE hub_agent_sync SET status=?,reason=? "
                "WHERE runtime_id=? AND receipt=? "
                "AND (status='pending' OR (status='failed' AND ?))",
                (status, reason, runtime_id, receipt, status == "verified"),
            ).rowcount:
                return False
            self.audit(
                db,
                actor,
                action,
                runtime_id,
                dict(status=status, reason=reason),
                "failure" if reason else "success",
            )
            return True

    def inspect(self, actor, record, receipt, result):
        if result["sync"] != "pending":
            return
        if record.state == RuntimeState.FAILED:
            result.update(sync="failed", reason="startup failed")
        elif record.state == RuntimeState.RUNNING:
            try:
                if not self.verify(record, receipt, wait=False):
                    return
                result["sync"] = "verified"
            except Exception as exc:  # pylint: disable=broad-except
                result.update(
                    sync="failed",
                    reason=f"readback: {type(exc).__name__}",
                )
        else:
            return
        self.finish(
            actor,
            "agent.readback",
            record.runtime_id,
            receipt,
            result["sync"],
            result["reason"],
        )

    def deliver(self, actor, receipts, *, retry=False, refresh=None):
        self.raise_failures(
            self.apply(actor, receipts, retry=retry, refresh=refresh),
        )

    def apply(self, actor, receipts, *, retry=False, refresh=None):
        """Apply all staged receipts and persist individual outcomes."""
        failures = {}
        for runtime_id, receipt in receipts.items():
            status, reason = "pending", None
            phase = "runtime"
            try:
                try:
                    record = self.service.status(runtime_id)
                except KeyError:
                    # An unprovisioned agent applies the receipt at first start.
                    record = None
                if record and (
                    record.state == RuntimeState.RUNNING
                    or (
                        retry
                        and record.state
                        in {RuntimeState.FAILED, RuntimeState.STOPPED}
                        and record.desired_state == RuntimeState.RUNNING
                    )
                ):
                    previous = (refresh or {}).get(runtime_id)
                    phase = "refresh" if previous else "restart"
                    running = (
                        record
                        if previous
                        else self.service.submit("sync", runtime_id).result()
                    )
                    if running.state == RuntimeState.RUNNING:
                        phase = "readback"
                        self.verify(
                            running,
                            receipt,
                            wait=True,
                            previous=previous,
                        )
                        status = "verified"
            except Exception as exc:  # pylint: disable=broad-except
                status = "failed"
                reason = f"{phase}: {type(exc).__name__}"
            saved = self.finish(
                actor,
                "agent.retry" if retry else "agent.sync",
                runtime_id,
                receipt,
                status,
                reason,
            )
            if saved and reason:
                failures[runtime_id] = reason
        return failures

    @staticmethod
    def raise_failures(failures):
        if failures:
            raise HTTPException(
                503,
                {
                    "saved": True,
                    "restart_failed": failures,
                    "message": "Saved. Sync failed",
                    "errors": [
                        f"{runtime_id} {reason}"
                        for runtime_id, reason in failures.items()
                    ],
                },
            )
