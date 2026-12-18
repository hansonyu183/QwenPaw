# -*- coding: utf-8 -*-
"""One current delivery receipt per member, independent of the usage ledger."""

import time
from uuid import uuid4

import httpx
from fastapi import HTTPException

from .models import RuntimeState


class MemberSync:
    def __init__(self, catalog, service, operations, runtime_url):
        self.runtime_url = runtime_url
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
    def stage(db, users):
        receipts = {uid: uuid4().hex for uid in users}
        db.executemany(
            "INSERT OR REPLACE INTO hub_member_sync VALUES (?,?,'pending',NULL)",
            receipts.items(),
        )
        return receipts

    def verify(self, record, receipt, *, wait):
        token = self.vault.get_runtime_secret(
            tenant_id=record.tenant_id,
            runtime_id=record.runtime_id,
            name="QWENPAW_RUNTIME_INTERNAL_TOKEN",
        )
        deadline = time.monotonic() + 60
        with httpx.Client(
            # The proxy URL may include an empty query. HTTPX joins a
            # relative path after the question mark unless it is removed.
            base_url=self.runtime_url(
                record,
                scheme="http",
                path="/api/",
            ).copy_with(query=None),
            headers={"X-QwenPaw-Runtime-Token": token},
            trust_env=False,
        ) as client:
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
            with self.store.connect() as db:
                policy = self.store.member_policy(db, record.owner_user_id)
            if {k: v["mode"] for k, v in actual.items()} != {
                k: v
                for k, v in policy.get("capabilities", {}).items()
                if v != "forbidden"
            }:
                raise ValueError
            return True

    def finish(self, actor, action, uid, receipt, status, reason):
        with self.store.connect() as db:
            if not db.execute(
                "UPDATE hub_member_sync SET status=?,reason=? "
                "WHERE user_id=? AND receipt=? AND (status='pending' OR ?)",
                (status, reason, uid, receipt, action != "member.readback"),
            ).rowcount:
                return
            self.audit(
                db,
                actor,
                action,
                uid,
                dict(status=status, reason=reason),
                "failure" if reason else "success",
            )

    def inspect(self, actor, uid, receipt, result):
        try:
            records = self.service.list(uid)
        except Exception:  # pylint: disable=broad-except
            # A provisioner outage must not hide the saved failure or retry.
            result["runtime"] = "unavailable"
            return
        result["runtime"] = records[0].state if records else "created"
        if result["sync"] != "pending" or not records:
            return
        record = records[0]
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
            "member.readback",
            uid,
            receipt,
            result["sync"],
            result["reason"],
        )

    def deliver(self, actor, receipts, *, retry=False):
        failures = {}
        for uid, receipt in receipts.items():
            status, reason = "pending", None
            phase = "runtime"
            try:
                for record in self.service.list(uid):
                    if record.state == RuntimeState.RUNNING or (
                        retry
                        and record.state
                        in {RuntimeState.FAILED, RuntimeState.STOPPED}
                        and record.desired_state == RuntimeState.RUNNING
                    ):
                        phase = "restart"
                        running = self.service.submit(
                            "sync",
                            record.runtime_id,
                        ).result()
                        if running.state == RuntimeState.RUNNING:
                            phase = "readback"
                            self.verify(running, receipt, wait=True)
                            status = "verified"
            except Exception as exc:  # pylint: disable=broad-except
                status = "failed"
                reason = f"{phase}: {type(exc).__name__}"
                failures[uid] = reason
            self.finish(
                actor,
                "member.retry" if retry else "member.sync",
                uid,
                receipt,
                status,
                reason,
            )
        if failures:
            raise HTTPException(
                503,
                {
                    "saved": True,
                    "restart_failed": failures,
                    "message": "Saved. Sync failed",
                    "errors": [
                        f"{uid} {reason}" for uid, reason in failures.items()
                    ],
                },
            )
