# -*- coding: utf-8 -*-
"""One current delivery receipt per agent, independent of the usage ledger."""

import json
import time
from uuid import uuid4

import httpx
from fastapi import HTTPException

from .models import RuntimeState
from .user_environment import browser_experimental
from .personal_access import native_agent_id
from .capabilities import resource_digest
from .resources import project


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
        receipts = {agent_id: uuid4().hex for agent_id in agents}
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

    def reconcile(self, record, agent_id, template):
        with self.runtime_client(record) as client:
            response = client.put(
                "tools/assignments",
                headers={
                    "X-Agent-Id": native_agent_id(record.runtime_id, agent_id),
                },
                json=template,
                timeout=90,
            ).raise_for_status()
        if response.json() == {"restart": True}:
            self.service.submit("sync", record.runtime_id).result()

    def verify(self, record, agent_id, receipt, *, wait, previous=None):
        deadline = time.monotonic() + 60
        with self.runtime_client(record) as client:
            native = native_agent_id(record.runtime_id, agent_id)
            client.headers["X-Agent-Id"] = native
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
                or native not in health["agents_loaded"]
            ):
                raise ValueError
            actual = client.get("tools/assignments").raise_for_status().json()
            models = client.get("models/hub-status").raise_for_status().json()
            with self.store.connect() as db:
                db.execute("BEGIN")
                if health.get("browser_experimental") != browser_experimental(
                    db,
                    record.owner_user_id,
                ):
                    raise ValueError("Runtime browser mismatch")
                policy = self.store.agent_policy(
                    db,
                    record.owner_user_id,
                    agent_id,
                )
                resources = project(db, agent_id)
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

    def finish(self, actor, action, agent_id, receipt, status, reason):
        with self.store.connect() as db:
            if not db.execute(
                "UPDATE hub_agent_sync SET status=?,reason=? "
                "WHERE agent_id=? AND receipt=? "
                "AND (status='pending' OR (status='failed' AND ?))",
                (status, reason, agent_id, receipt, status == "verified"),
            ).rowcount:
                return False
            self.audit(
                db,
                actor,
                action,
                agent_id,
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
                if not self.verify(
                    record,
                    result["agent_id"],
                    receipt,
                    wait=False,
                ):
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
            result["agent_id"],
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
        with self.store.connect() as db:
            active = dict(
                db.execute(
                    "SELECT agent_id,runtime_id FROM hub_agent_policies "
                    "JOIN hub_user_runtimes USING(user_id) WHERE enabled "
                    "AND agent_id IN (SELECT key FROM json_each(?))",
                    (json.dumps(receipts),),
                ),
            )
        restarted = {}
        restart_ids = {
            active[k]
            for k in receipts
            if k in active and k not in (refresh or {})
        }
        for agent_id, receipt in receipts.items():
            runtime_id = active.get(agent_id)
            if not runtime_id:
                continue
            status, reason, phase = "pending", None, "runtime"
            try:
                try:
                    record = self.service.status(runtime_id)
                except KeyError:
                    continue
                if record.state == RuntimeState.RUNNING or (
                    retry and record.desired_state == RuntimeState.RUNNING
                ):
                    previous = (refresh or {}).get(agent_id)
                    if runtime_id in restart_ids:
                        phase = "restart"
                        previous = None
                        if runtime_id not in restarted:
                            restarted[runtime_id] = self.service.submit(
                                "sync",
                                runtime_id,
                            )
                        record = restarted[runtime_id].result()
                    if record.state == RuntimeState.RUNNING:
                        phase = "readback"
                        self.verify(
                            record,
                            agent_id,
                            receipt,
                            wait=True,
                            previous=previous,
                        )
                        status = "verified"
            except Exception as exc:
                status = "failed"
                reason = f"{phase}: {type(exc).__name__}"
            saved = self.finish(
                actor,
                "agent.retry" if retry else "agent.sync",
                agent_id,
                receipt,
                status,
                reason,
            )
            if saved and reason:
                failures[agent_id] = reason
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
                        f"{agent_id} {reason}"
                        for agent_id, reason in failures.items()
                    ],
                },
            )
