import asyncio
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from loguru import logger

import sys

BASE_DIR = Path(__file__).resolve().parent.parent
BACKEND_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import db
import diagnostics
import vobiz_api

class OutboundDialer:
    """Manages an operator-specific outbound call queue, OBD campaign execution, and live call tracking."""

    def __init__(self, operator: str = "default"):
        self.operator = operator
        self.status = "idle"
        self.queue: List[Dict[str, Any]] = []
        self.active_call: Optional[Dict[str, Any]] = None
        self.last_call: Optional[Dict[str, Any]] = None
        self.dialer_task: Optional[asyncio.Task] = None
        self.cooldown_seconds = float(os.getenv("OUTBOUND_COOLDOWN_SEC", "3.0"))
        self.batches: List[Dict[str, Any]] = []
        self.current_batch_id: Optional[str] = None
        self.total_batch_leads: int = 0
        self.selected_template_id: str = "production_callback_conversion"

    # Enrich each CRM lead with latest AI voice agent disposition
    def _enrich_with_ai_disposition(self, calls: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        try:
            import re
            ai_map = db.get_latest_ai_call_by_phone()
            for c in calls:
                num = c.get("phone_number") or ""
                digits = re.sub(r"\D", "", str(num))[-10:]
                if digits and digits in ai_map:
                    ai_info = ai_map[digits]
                    c["ai_disposition"] = ai_info.get("disposition")
                    c["ai_call_uuid"] = ai_info.get("call_uuid")
                    c["ai_call_time"] = ai_info.get("created_at")
                    c["ai_duration"] = ai_info.get("duration", 0)
                else:
                    c["ai_disposition"] = None
                    c["ai_call_uuid"] = None
                    c["ai_call_time"] = None
                    c["ai_duration"] = 0
        except Exception as enrich_err:
            logger.warning(f"Failed to enrich CRM leads with AI disposition: {enrich_err}")
        return calls

    # Fetch pending calls from CRM (direct MongoDB primary, node service fallback)
    def fetch_crm_pending(
        self,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        status: Optional[str] = "pending",
    ) -> List[Dict[str, Any]]:
        try:
            return db.fetch_crm_missed_calls(start_date, end_date, status)
        except Exception as exc:
            logger.warning(f"Native MongoDB CRM fetch failed: {exc}")
            return []

    # Queue a list of leads for outbound calling
    def _build_queue_entry(self, lead: Dict[str, Any], batch_id: str) -> Dict[str, Any]:
        """Build a normalized dialer queue entry preserving CRM/Excel lead context."""
        lead_ctx = db.extract_lead_context(lead)
        clean_name = lead_ctx.get("customer_name") or lead.get("customer_name") or lead.get("customerName", "")
        return {
            "id": lead.get("id") or str(time.time()),
            "phone_number": lead.get("phone_number") or lead.get("customerNumber"),
            "customer_name": clean_name,
            "source": lead_ctx.get("source") or lead.get("source") or lead.get("marketing_source", ""),
            "lead_context": lead_ctx,
            "batch_id": batch_id,
            "status": "pending",
            "queued_at": time.time(),
        }

    # Queue new leads or append to running batch
    def queue_leads(
        self,
        leads: List[Dict[str, Any]],
        batch_name: Optional[str] = None,
        source_filter: Optional[str] = None,
        template_id: Optional[str] = None,
        append: bool = False,
        created_by: Optional[str] = None,
    ) -> str:
        # If append requested and there is an active running batch, append without clearing queue
        if append and self.current_batch_id:
            batch_id = self.current_batch_id
            added_count = 0
            for lead in leads:
                entry = self._build_queue_entry(lead, batch_id)
                if entry["phone_number"]:
                    self.queue.append(entry)
                    added_count += 1

            db.append_leads_to_batch(batch_id, [dict(l) for l in leads])
            self.total_batch_leads += added_count
            logger.info(f"Appended {added_count} leads to running batch {batch_id} without stopping queue")
            return batch_id

        batch_id = f"BATCH-{self.operator.upper()}-{datetime_now_str()}"
        self.current_batch_id = batch_id
        self.queue.clear()

        effective_template_id = template_id or self.selected_template_id
        tpl = db.get_template(effective_template_id)

        for lead in leads:
            entry = self._build_queue_entry(lead, batch_id)
            if entry["phone_number"]:
                self.queue.append(entry)

        batch_doc = {
            "batch_id": batch_id,
            "name": batch_name or f"Batch {time.strftime('%Y-%m-%d %H:%M')}",
            "source_filter": source_filter or "CRM Missed Calls",
            "template_id": effective_template_id,
            "template_name": (tpl.get("name") if tpl else effective_template_id) or "Standard",
            "greeting_text": tpl.get("greeting_telugu") if tpl else None,
            "system_prompt": tpl.get("system_prompt") if tpl else None,
            "greeting_audio_path": tpl.get("greeting_audio_path") if tpl else None,
            "total_leads": len(self.queue),
            "leads": [dict(l) for l in leads],
            "status": "active",
            "created_by": created_by or "Operator",
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "started_at": time.time(),
        }
        db.save_batch(batch_doc)
        self.total_batch_leads = len(self.queue)
        logger.info(f"Queued {len(self.queue)} leads into batch {batch_id} (Template: {effective_template_id})")
        return batch_id

    # Resume the same batch by loading only uncalled/pending leads into the dialer queue without creating a new batch
    def resume_batch(self, batch_id: str) -> Dict[str, Any]:
        b_col = db.get_batches_collection()
        c_col = db.get_collection()
        batch_doc = b_col.find_one({"batch_id": batch_id}) if b_col is not None else None

        if not batch_doc:
            return {"ok": False, "error": f"Batch {batch_id} not found"}

        # Find all numbers already dialed in this batch
        dialed_phones = set()
        if c_col is not None:
            for c in c_col.find({"batch_id": batch_id}, {"phone_number": 1, "customerNumber": 1}):
                num = c.get("phone_number") or c.get("customerNumber")
                if num:
                    digits = "".join(ch for ch in str(num) if ch.isdigit())[-10:]
                    if digits:
                        dialed_phones.add(digits)

        # Extract only uncalled leads from original saved leads list
        saved_leads = batch_doc.get("leads", [])
        pending_leads = []
        for lead in saved_leads:
            num = lead.get("phone_number") or lead.get("customerNumber")
            if num:
                digits = "".join(ch for ch in str(num) if ch.isdigit())[-10:]
                if digits and digits not in dialed_phones:
                    pending_leads.append(lead)

        if not pending_leads:
            return {"ok": False, "error": "All leads in this batch have already been dialed. No pending leads remaining."}

        # Keep the exact same batch_id and load only pending leads
        self.current_batch_id = batch_id
        self.queue.clear()
        self.total_batch_leads = batch_doc.get("total_leads") or len(saved_leads)

        effective_template_id = batch_doc.get("template_id") or self.selected_template_id
        self.selected_template_id = effective_template_id

        for lead in pending_leads:
            entry = self._build_queue_entry(lead, batch_id)
            if entry["phone_number"]:
                self.queue.append(entry)

        # Mark batch status active in database
        if b_col is not None:
            b_col.update_one({"batch_id": batch_id}, {"$set": {"status": "active"}})

        logger.info(f"Resumed batch {batch_id}: loaded {len(self.queue)} pending leads without creating a new batch")
        return {
            "ok": True,
            "batch_id": batch_id,
            "resumed": len(self.queue),
            "total_leads": self.total_batch_leads,
            "name": batch_doc.get("name") or batch_id,
        }

    # Re-run a previous batch by re-queueing its leads
    def rerun_batch(self, batch_id: str, mode: str = "all") -> Dict[str, Any]:
        b_col = db.get_batches_collection()
        c_col = db.get_collection()
        batch_doc = b_col.find_one({"batch_id": batch_id}) if b_col is not None else None

        leads_to_queue = []

        # Primary: use saved leads list from batch document
        if batch_doc and batch_doc.get("leads"):
            saved = batch_doc["leads"]
            if mode == "unreached" and c_col is not None:
                reached_nums = set()
                for c in c_col.find({"batch_id": batch_id, "disposition": {"$in": ["interested", "inquiry_drop"]}}):
                    if c.get("phone_number"):
                        reached_nums.add(c["phone_number"][-10:])
                leads_to_queue = [l for l in saved if str(l.get("phone_number", ""))[-10:] not in reached_nums]
            else:
                leads_to_queue = list(saved)

        # Fallback: reconstruct from call records in database
        if not leads_to_queue and c_col is not None:
            for c in c_col.find({"batch_id": batch_id}).sort("created_at", 1):
                disp = c.get("disposition")
                if mode == "unreached" and disp in ("interested", "inquiry_drop"):
                    continue
                num = c.get("phone_number")
                if num:
                    leads_to_queue.append({
                        "id": str(time.time()),
                        "phone_number": num,
                        "customer_name": c.get("customer_name") or "",
                        "source": f"Re-run of {batch_id}",
                        "call_time": c.get("started") or c.get("callTimestamp") or c.get("created_at") or "",
                        "crm_disposition": disp or "",
                        "notes": c.get("reason") or c.get("dispositionNotes") or "",
                    })

        if not leads_to_queue:
            return {"ok": False, "error": f"No leads found to re-run for batch {batch_id}"}

        orig_name = (batch_doc.get("name") if batch_doc else batch_id) or "Batch"
        clean_name = orig_name.replace("Re-run (", "").rstrip(")")
        new_name = f"Re-run ({clean_name})"
        orig_template_id = batch_doc.get("template_id") if batch_doc else None
        new_batch_id = self.queue_leads(
            leads=leads_to_queue,
            batch_name=new_name,
            source_filter=f"Re-run of {batch_id}",
            template_id=orig_template_id,
        )
        return {"ok": True, "batch_id": new_batch_id, "queued": len(leads_to_queue), "name": new_name}

    # Check and clear stuck orphan calls exceeding carrier thresholds
    def _check_watchdog(self):
        if not self.active_call:
            return
        elapsed = time.time() - self.active_call.get("started_at", time.time())
        status = self.active_call.get("status", "dialing")
        uuid = self.active_call.get("call_uuid", "")
        if (status == "dialing" and elapsed > 60.0) or (status == "in_call" and elapsed > 1800.0):
            logger.warning(f"Watchdog terminating stuck call {uuid} ({status}) after {elapsed:.1f}s")
            try:
                db.finalize_call(
                    call_uuid=uuid,
                    status="hung_up",
                    fallback_disposition="no_answer" if status == "dialing" else "dropped",
                    disposition="no_answer" if status == "dialing" else "dropped",
                    reason="Watchdog timeout - carrier response or hangup webhook expired",
                )
            except Exception as exc:
                logger.error(f"Error finalizing stuck call {uuid} in watchdog: {exc}")
            finally:
                self.on_call_ended(uuid)

    # Calculate live counters for dialer UI
    def get_kpi_counts(self) -> Dict[str, int]:
        self._check_watchdog()
        is_dialing = 1 if (self.active_call and self.active_call.get("status") == "dialing") else 0
        is_incall = 1 if (self.active_call and self.active_call.get("status") == "in_call") else 0

        # When no batch is active, counters stay clean at 0
        if not self.current_batch_id:
            return {
                "total": len(self.queue),
                "pending": sum(1 for item in self.queue if item["status"] == "pending"),
                "dialing": is_dialing,
                "in_call": is_incall,
                "active": 1 if self.active_call else 0,
                "interested": 0,
                "not_interested": 0,
                "wrong_number": 0,
                "not_talking": 0,
                "no_answer": 0,
                "dropped": 0,
                "retry_scheduled": 0,
            }

        # Calculate batch-wise metrics from MongoDB for current batch
        batch_metrics = db.get_batch_metrics(self.current_batch_id)
        pending_in_queue = sum(1 for item in self.queue if item["status"] == "pending")
        total_leads = getattr(self, "total_batch_leads", 0) or (batch_metrics.get("dialed", 0) + pending_in_queue)
        if total_leads == 0:
            total_leads = len(self.queue)

        return {
            "total": total_leads,
            "pending": pending_in_queue,
            "dialed": batch_metrics.get("dialed", 0),
            "dialing": is_dialing,
            "in_call": is_incall,
            "active": 1 if self.active_call else 0,
            "interested": batch_metrics.get("interested", 0),
            "not_interested": batch_metrics.get("not_interested", 0),
            "wrong_number": batch_metrics.get("wrong_number", 0),
            "not_talking": batch_metrics.get("not_talking", 0),
            "no_answer": batch_metrics.get("no_answer", 0),
            "dropped": batch_metrics.get("dropped", 0),
            "retry_scheduled": 0,
        }

    # Set active call reference
    def set_active_call(
        self,
        call_uuid: str,
        phone_number: str,
        customer_name: str = "",
        status: str = "dialing",
        batch_id: Optional[str] = None,
        template_id: Optional[str] = None,
        lead_context: Optional[Dict[str, Any]] = None,
    ):
        self.active_call = {
            "call_uuid": call_uuid,
            "phone_number": phone_number,
            "customer_name": customer_name,
            "batch_id": batch_id or self.current_batch_id,
            "template_id": template_id or self.selected_template_id,
            "lead_context": lead_context or {},
            "status": status,
            "started_at": time.time(),
        }

    # Update active call phase status
    def set_call_status(self, call_uuid: str, status: str = "in_call"):
        if self.active_call:
            if not call_uuid or self.active_call.get("call_uuid") == call_uuid:
                self.active_call["status"] = status

    # Start automated dialer loop
    def start(self, public_url: str):
        if self.status == "running":
            return
        self.status = "running"
        logger.info("Outbound dialer started")
        if not self.dialer_task or self.dialer_task.done():
            self.dialer_task = asyncio.create_task(self._dial_loop(public_url))

    # Pause dialer loop
    def pause(self):
        self.status = "paused"
        logger.info("Outbound dialer paused")

    # Resume dialer loop
    def resume(self, public_url: str):
        self.start(public_url)

    # Stop dialer and cancel active background loop
    def stop(self):
        self.status = "idle"
        if self.dialer_task and not self.dialer_task.done():
            self.dialer_task.cancel()
        logger.info("Outbound dialer stopped")

    # Clear pending queue and reset batch
    def clear(self):
        self.reset()

    # Reset dialer state, queue, and active batch counters
    def reset(self):
        self.stop()
        self.queue.clear()
        self.active_call = None
        self.last_call = None
        self.total_batch_leads = 0
        if self.current_batch_id:
            db.finalize_batch(self.current_batch_id, status="completed")
            self.current_batch_id = None
        logger.info("Dialer queue and batch counters reset")

    # Continuous background worker placing calls sequentially
    async def _dial_loop(self, public_url: str):
        answer_url = f"{public_url}/answer"
        hangup_url = f"{public_url}/hangup"

        while self.status == "running":
            if self.active_call is not None:
                await asyncio.sleep(1.0)
                continue

            pending_item = next((item for item in self.queue if item["status"] == "pending"), None)
            if not pending_item:
                logger.info("No more pending calls in queue. Switching dialer to idle.")
                self.status = "idle"
                if self.current_batch_id:
                    db.finalize_batch(self.current_batch_id, status="completed")
                break

            target_phone = pending_item["phone_number"]
            pending_item["status"] = "dialing"
            batch_id = pending_item.get("batch_id") or self.current_batch_id
            lead_id = pending_item.get("id", "")
            lead_name = pending_item.get("customer_name", "")
            lead_ctx = pending_item.get("lead_context") or {}
            logger.info(f"Dialer initiating call to {target_phone} (batch: {batch_id})")

            call_answer_url = f"{public_url}/answer?batch_id={batch_id}&lead_id={lead_id}&to={target_phone}&template_id={self.selected_template_id}&operator={self.operator}"
            call_hangup_url = f"{public_url}/hangup?batch_id={batch_id}&lead_id={lead_id}&to={target_phone}&operator={self.operator}"

            try:
                res = await vobiz_api.place_call(
                    to_number=target_phone,
                    answer_url=call_answer_url,
                    hangup_url=call_hangup_url,
                )
                call_uuid = res.get("request_uuid") or res.get("call_uuid") or pending_item["id"]
                pending_item["call_uuid"] = call_uuid
                self.set_active_call(
                    call_uuid=call_uuid,
                    phone_number=target_phone,
                    customer_name=lead_name,
                    status="dialing",
                    batch_id=batch_id,
                    template_id=self.selected_template_id,
                    lead_context=lead_ctx,
                )
                tracer = diagnostics.get_tracer(call_uuid, phone_number=target_phone, batch_id=batch_id)
                tracer.record_event("call_initiated", {
                    "to": target_phone,
                    "customer_name": lead_name,
                    "batch_id": batch_id,
                    "lead_id": lead_id,
                })
                tracer.record_event("carrier_dispatched", {
                    "request_uuid": call_uuid,
                    "message": res.get("message", "call placed"),
                    "api_id": res.get("api_id", ""),
                })
                db.record_call_start(
                    call_uuid=call_uuid,
                    phone_number=target_phone,
                    batch_id=batch_id,
                    metadata={"customer_name": lead_name, "lead_context": lead_ctx, "lead_id": lead_id, "status": "dialing", "operator": self.operator, "created_by": self.operator},
                )
            except Exception as exc:
                logger.error(f"Dialer failed to dial {target_phone}: {exc}")
                pending_item["status"] = "failed"
                tracer = diagnostics.get_tracer(pending_item.get("id", str(time.time())), phone_number=target_phone, batch_id=batch_id)
                tracer.record_error("api_call_failed", str(exc))
                self.active_call = None

            # Cooldown interval between calls
            await asyncio.sleep(self.cooldown_seconds)

    # Callback when call terminates to update dialer state
    def on_call_ended(self, call_uuid: str):
        if self.active_call and (not call_uuid or self.active_call.get("call_uuid") == call_uuid):
            duration = round(time.time() - self.active_call.get("started_at", time.time()), 1)
            doc = db.get_call(call_uuid)
            t_enabled = db.is_transcript_enabled()
            self.last_call = {
                **self.active_call,
                "duration": doc.get("duration", duration) if doc else duration,
                "disposition": doc.get("disposition", "completed") if doc else "completed",
                "ended_at": time.time(),
                "turns": (doc.get("turns", []) if doc else []) if t_enabled else [],
                "diagnostic": doc.get("diagnostic", {}) if doc else {},
            }
            self.active_call = None
        for item in self.queue:
            if item.get("call_uuid") == call_uuid:
                item["status"] = "completed"
                break

    # Format live dialer status payload for UI polling
    def get_status_payload(self) -> Dict[str, Any]:
        kpi = self.get_kpi_counts()
        next_lead = next((i for i in self.queue if i["status"] == "pending"), None)
        t_enabled = db.is_transcript_enabled()

        active_list: List[Dict[str, Any]] = []
        if self.active_call:
            uuid = self.active_call.get("call_uuid", "")
            doc = db.get_call(uuid) if uuid else None
            turns = (doc.get("turns", []) if doc else []) if t_enabled else []
            elapsed = int(time.time() - self.active_call.get("started_at", time.time()))

            ac_obj = {
                "call_uuid": uuid,
                "phone_number": self.active_call.get("phone_number", ""),
                "customer_name": self.active_call.get("customer_name", ""),
                "status": self.active_call.get("status", "in_call"),
                "elapsed_sec": max(0, elapsed),
                "started_at": self.active_call.get("started_at"),
                "turns": turns,
                "transcripts": turns,
            }
            active_list.append(ac_obj)

        recent = db.get_recent_calls(1)
        last_rec = recent[0] if recent else None
        last_completed = None
        if self.last_call:
            last_completed = {**self.last_call, "turns": self.last_call.get("turns", []) if t_enabled else []}
        elif last_rec:
            last_completed = {
                "call_uuid": last_rec.get("call_uuid", ""),
                "phone_number": last_rec.get("phone_number", ""),
                "customer_name": last_rec.get("customer_name") or "",
                "disposition": last_rec.get("disposition", "completed"),
                "duration": last_rec.get("duration", 0),
                "ended_at": last_rec.get("ended_at_epoch") or time.time(),
                "turns": (last_rec.get("turns", []) if t_enabled else []),
                "diagnostic": last_rec.get("diagnostic", {}),
            }

        return {
            "status": self.status,
            "is_running": self.status == "running",
            "is_paused": self.status == "paused",
            "running": self.status == "running",
            "paused": self.status == "paused",
            "transcript_enabled": t_enabled,
            "stats": kpi,
            "kpis": kpi,
            "counts": kpi,
            "channels_active": len(active_list),
            "total_queued": len(self.queue),
            "pending_count": kpi["pending"],
            "active_calls": active_list,
            "active_call": active_list[0] if active_list else None,
            "last_completed_call": last_completed,
            "last_call": last_completed,
            "next_call": next_lead,
            "next_in_queue": next_lead,
            "did": os.getenv("FROM_NUMBER", ""),
            "selected_template_id": self.selected_template_id,
            "current_batch_id": self.current_batch_id,
            "batch_id": self.current_batch_id,
        }

    # Set active campaign template for ad-hoc dials and upcoming batches
    def set_selected_template(self, template_id: str) -> None:
        self.selected_template_id = template_id
        logger.info(f"Active campaign template set to: {template_id}")
        tpl = db.get_template(template_id)
        if self.current_batch_id and tpl:
            db.update_batch_template(
                batch_id=self.current_batch_id,
                template_id=template_id,
                template_name=tpl.get("name", template_id),
                greeting_text=tpl.get("greeting_telugu", ""),
                system_prompt=tpl.get("system_prompt", ""),
                greeting_audio_path=tpl.get("greeting_audio_path") or f"assets/greeting_{template_id}_16k.pcm",
            )

# Multi-operator dialer manager to support separate live dialers per user
class MultiOperatorDialerManager:
    def __init__(self):
        self._dialers: Dict[str, OutboundDialer] = {}

    def get_dialer(self, operator: Optional[str] = None) -> OutboundDialer:
        op = (operator or "default").strip().lower()
        if op not in self._dialers:
            self._dialers[op] = OutboundDialer(operator=op)
        return self._dialers[op]

    def find_dialer_by_call_uuid(self, call_uuid: str) -> Optional[OutboundDialer]:
        for d in self._dialers.values():
            if d.active_call and d.active_call.get("call_uuid") == call_uuid:
                return d
            if any(item.get("call_uuid") == call_uuid for item in d.queue):
                return d
        return None

manager = MultiOperatorDialerManager()
dialer = manager.get_dialer("default")

# Generate compact ISO-like timestamp string
def datetime_now_str() -> str:
    return time.strftime("%Y%m%d-%H%M%S")
