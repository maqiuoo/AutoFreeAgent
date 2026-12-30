"""Telegram application construction and allowlisted message handling."""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid

from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from autofreeagent.approvals import ApprovalError, ApprovalLedger, ApprovalRequired
from autofreeagent.api_catalog import ApiCatalog
from autofreeagent.classification import classify_text
from autofreeagent.config import Settings
from autofreeagent.data_policy import Classification
from autofreeagent.model_client import ModelServiceError
from autofreeagent.reports import (
    WeeklyReportService,
    build_weekly_snapshot,
    format_weekly_snapshot,
)
from autofreeagent.resource_pool import ResourcePool
from autofreeagent.scheduler import TaskRejected, TaskScheduler, TaskSpec
from autofreeagent.skills import SkillLibrary

logger = logging.getLogger(__name__)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update, context):
        return
    if update.effective_message is not None:
        await update.effective_message.reply_text(
            "Send a text message for an L0/L1 question. Use /ask_sensitive for L2 content; "
            "possible charges and L2 requests need /approve. Use /task with a JSON list of "
            "sandbox operations, /skills, or /weekly_report in this private chat."
        )


async def answer_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update, context):
        return
    message = update.effective_message
    if message is None or not message.text:
        return

    model_client: ResourcePool = context.application.bot_data["model_client"]
    classification = classify_text(message.text)
    if classification is Classification.L3_CREDENTIAL:
        await message.reply_text(
            "Credential-like text is never sent to the model. If it is a real secret, revoke it."
        )
        return
    try:
        answer = await model_client.complete(
            message.text,
            classification=classification,
            requester=str(update.effective_user.id),
        )
    except ApprovalRequired as required:
        await _queue_model_request(
            update,
            context,
            required,
            message.text,
            classification,
        )
        return
    except ModelServiceError:
        logger.warning("Model request failed; check provider configuration and availability")
        await message.reply_text(_model_unavailable_message(context))
        return
    await message.reply_text(answer)


async def ask_sensitive(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update, context):
        return
    message = update.effective_message
    if message is None or not context.args:
        return
    user_text = _command_text(message.text)
    if len(user_text.encode("utf-8")) > 16 * 1024:
        await message.reply_text("Sensitive request exceeds the 16 KiB limit.")
        return
    if classify_text(user_text) is Classification.L3_CREDENTIAL:
        await message.reply_text(
            "Credential-like text is never sent to the model. If it is a real secret, revoke it."
        )
        return
    try:
        answer = await _model_client(context).complete(
            user_text,
            classification=Classification.L2_SENSITIVE,
            requester=str(update.effective_user.id),
        )
    except ApprovalRequired as required:
        await _queue_model_request(
            update,
            context,
            required,
            user_text,
            Classification.L2_SENSITIVE,
        )
    except ModelServiceError:
        await message.reply_text(_model_unavailable_message(context))
    except PermissionError:
        await message.reply_text("No eligible model resource is available for this request.")
    else:
        await message.reply_text(answer)


async def ask_internal(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update, context):
        return
    message = update.effective_message
    if message is None or not context.args:
        return
    user_text = _command_text(message.text)
    if classify_text(user_text) is Classification.L3_CREDENTIAL:
        await message.reply_text(
            "Credential-like text is never sent to the model. If it is a real secret, revoke it."
        )
        return
    classification = (
        Classification.L2_SENSITIVE
        if classify_text(user_text) is Classification.L2_SENSITIVE
        else Classification.L1_INTERNAL
    )
    try:
        answer = await _model_client(context).complete(
            user_text,
            classification=classification,
            requester=str(update.effective_user.id),
        )
    except ApprovalRequired as required:
        await _queue_model_request(
            update,
            context,
            required,
            user_text,
            classification,
        )
    except ModelServiceError:
        await message.reply_text(_model_unavailable_message(context))
    except PermissionError:
        await message.reply_text("No eligible model resource is available for this request.")
    else:
        await message.reply_text(answer)


async def submit_task(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update, context):
        return
    message = update.effective_message
    if message is None or not context.args:
        await _reply(message, 'Usage: /task {"steps":[{"operation":"list_files"}]}')
        return
    raw = _command_text(message.text)
    if len(raw.encode("utf-8")) > 16 * 1024:
        await message.reply_text("Task plan exceeds the 16 KiB limit.")
        return
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict) or set(payload) - {"steps", "requires_gui"}:
            raise ValueError
        steps = payload.get("steps")
        if (
            not isinstance(steps, list)
            or any(not isinstance(step, dict) for step in steps)
            or not isinstance(payload.get("requires_gui", False), bool)
        ):
            raise ValueError
        task = TaskSpec(
            task_id=uuid.uuid4().hex,
            steps=tuple(steps),
            requires_gui=payload.get("requires_gui", False),
            owner_id=update.effective_user.id,
        )
        state = context.application.bot_data["task_scheduler"].submit(task)
    except (json.JSONDecodeError, ValueError, TaskRejected):
        await message.reply_text("Task plan is invalid or exceeds configured limits.")
        return
    await message.reply_text(
        f"Sandbox task queued: {state.task_id}. Check with /task_status {state.task_id}."
    )


async def task_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update, context):
        return
    message = update.effective_message
    if message is None or not context.args:
        return
    state = _owned_task(context, context.args[0], update.effective_user.id)
    if state is None:
        await message.reply_text("Task was not found or is not yours.")
        return
    reply = (
        f"Task {state.task_id}: {state.status}; "
        f"{state.completed_steps} step(s) completed."
    )
    if state.approval_request_id:
        reply += f" Approval required: /pending"
    if state.error:
        reply += f" {state.error}"
    await message.reply_text(reply)


async def task_result(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update, context):
        return
    message = update.effective_message
    if message is None or not context.args:
        return
    state = _owned_task(context, context.args[0], update.effective_user.id)
    if state is None or state.status != "completed":
        await message.reply_text("Completed task result was not found or is not yours.")
        return
    if not state.results_available:
        await message.reply_text(
            "Task status was recovered after a restart, but task results are not persisted."
        )
        return
    if len(context.args) > 2:
        return
    if len(context.args) == 1:
        result = state.results
    else:
        try:
            result = state.results[int(context.args[1])]
        except (ValueError, IndexError):
            await message.reply_text("Result step index is unavailable.")
            return
    serialized = json.dumps(result, ensure_ascii=False, indent=2)
    if len(serialized) > 3500:
        serialized = serialized[:3500] + "\n… truncated; results remain local to the task."
    await message.reply_text(serialized)


async def cancel_task(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update, context):
        return
    message = update.effective_message
    if message is None or not context.args:
        return
    task_id = context.args[0]
    state = _owned_task(context, task_id, update.effective_user.id)
    if state is None:
        await message.reply_text("Task was not found or is not yours.")
        return
    cancelled = await context.application.bot_data["task_scheduler"].cancel(task_id)
    await message.reply_text("Task cancelled." if cancelled else "Task is no longer running.")


async def list_pending(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update, context):
        return
    message = update.effective_message
    if message is None:
        return
    approvals: ApprovalLedger = context.application.bot_data["approvals"]
    pending = approvals.pending(requester=str(update.effective_user.id))
    if not pending:
        await message.reply_text("There are no pending approvals.")
        return
    summary = "\n".join(
        f"{item.request_id}: {item.action} — {item.summary}"
        for item in pending[:10]
    )
    await message.reply_text(summary)


async def decide_approval(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update, context):
        return
    message = update.effective_message
    if message is None or len(context.args) != 2 or context.args[0] not in {"yes", "no"}:
        return
    request_id = context.args[1]
    pending_requests = context.application.bot_data.get("pending_model_requests", {})
    pending_request = pending_requests.get(request_id)
    if pending_request and pending_request[0] != update.effective_user.id:
        await message.reply_text("This request belongs to another user.")
        return
    try:
        approval = context.application.bot_data["approvals"].decide(
            request_id,
            approved=context.args[0] == "yes",
            requester=str(update.effective_user.id),
        )
    except ApprovalError:
        await message.reply_text("Approval was not pending, had expired, or could not be found.")
        return

    scheduler: TaskScheduler | None = context.application.bot_data["task_scheduler"]
    resumed = False
    if context.args[0] == "no":
        if scheduler is not None:
            scheduler.deny_approval(request_id)
        pending_requests.pop(request_id, None)
    elif scheduler is not None:
        resumed = scheduler.resume_approved(request_id)
    if pending_request and context.args[0] == "yes":
        owner_id, user_text, classification = pending_requests.pop(request_id)
        try:
            answer = await _model_client(context).complete(
                user_text,
                classification=classification,
                approval_id=request_id,
                requester=str(owner_id),
            )
        except ApprovalRequired as required:
            await _queue_model_request(
                update, context, required, user_text, classification
            )
            return
        except (ModelServiceError, ApprovalError, PermissionError):
            await message.reply_text("No eligible model resource is available for this request.")
            return
        await message.reply_text(answer)
        return
    if context.args[0] == "no":
        await message.reply_text("Approval denied.")
    elif resumed:
        await message.reply_text("Approval recorded; the sandbox task resumed.")
    elif scheduler is not None and context.args[0] == "yes":
        task_id = approval.resource_id.partition(":")[0]
        state = scheduler.get_task(task_id, owner_id=update.effective_user.id)
        if state is not None and state.status == "cancelled" and state.error:
            await message.reply_text(
                "Approval recorded, but the task was cancelled and will not resume. "
                "Submit a new task if it is still needed."
            )
        else:
            await message.reply_text("Approval recorded.")
    else:
        await message.reply_text("Approval recorded.")


async def skill_feedback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update, context):
        return
    message = update.effective_message
    if message is None or len(context.args) != 3:
        return
    name, raw_version, raw_rating = context.args
    try:
        version = int(raw_version)
        rating = 1 if raw_rating == "+" else -1 if raw_rating == "-" else 0
        if rating == 0:
            raise ValueError
        library: SkillLibrary = context.application.bot_data["skill_library"]
        library.feedback(name, version, user_id=str(update.effective_user.id), rating=rating)
    except (ValueError, KeyError):
        await message.reply_text("Usage: /skill_feedback NAME VERSION +|-")
        return
    await message.reply_text("Skill feedback recorded.")


async def list_skills(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update, context):
        return
    message = update.effective_message
    if message is None:
        return
    skills: SkillLibrary = context.application.bot_data["skill_library"]
    versions = skills.list_skills()
    if not versions:
        await message.reply_text("No local skills have been saved.")
        return
    await message.reply_text(
        "\n".join(f"{skill.name}: v{skill.version}" for skill in versions[:20])
    )


async def add_skill(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update, context):
        return
    message = update.effective_message
    if message is None or len(context.args) < 2:
        return
    name = context.args[0]
    content = " ".join(context.args[1:])
    try:
        skill = context.application.bot_data["skill_library"].create(name, content)
    except (ValueError, sqlite3.IntegrityError):
        await message.reply_text("Skill name already exists or content is invalid.")
        return
    await message.reply_text(f"Saved local skill {skill.name} v{skill.version}.")


async def list_api_candidates(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not _is_allowed(update, context):
        return
    message = update.effective_message
    if message is None:
        return
    catalog: ApiCatalog = context.application.bot_data["api_catalog"]
    candidates = catalog.list_candidates()
    if not candidates:
        await message.reply_text("The local API catalog is empty; no online discovery was run.")
        return
    await message.reply_text(
        "\n".join(
            f"{item['candidate_id']}: {item['name']} — {item['status']}; "
            f"policy={item['training_policy']}; reviewer={item['policy_reviewer'] or 'none'}"
            for item in candidates[:8]
        )
    )


async def approve_api_candidate(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not _is_allowed(update, context):
        return
    message = update.effective_message
    if message is None or not context.args or len(context.args) > 2:
        return
    catalog: ApiCatalog = context.application.bot_data["api_catalog"]
    try:
        result = catalog.approve_for_manual_setup(
            context.args[0],
            approvals=context.application.bot_data["approvals"],
            approval_id=context.args[1] if len(context.args) == 2 else None,
            requester=str(update.effective_user.id),
        )
    except ApprovalRequired as required:
        await message.reply_text(
            "Review the candidate's provider endpoint, terms, privacy, and current policy "
            "attestation before approving manual setup with "
            f"/approve yes {required.request_id}."
        )
        return
    except (KeyError, ValueError, PermissionError):
        await message.reply_text(
            "Candidate is excluded or still needs verified terms/privacy and policy review."
        )
        return
    await message.reply_text(
        f"Candidate moved to {result['status']}; no registration or API key was created. "
        "Register with the provider yourself and configure any key through local secrets."
    )


async def undo_skill(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update, context):
        return
    message = update.effective_message
    if message is None or len(context.args) != 2:
        return
    try:
        library: SkillLibrary = context.application.bot_data["skill_library"]
        restored = library.undo(context.args[0], int(context.args[1]))
    except (ValueError, KeyError):
        await message.reply_text("Undo target is unavailable or no longer current.")
        return
    await message.reply_text(
        f"Restored a new version of {restored.name}: v{restored.version}."
    )


async def weekly_report(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update, context):
        return
    message = update.effective_message
    if message is None:
        return
    report_service: WeeklyReportService | None = context.application.bot_data.get(
        "report_service"
    )
    if report_service is not None:
        snapshot = report_service.generate_now()
    else:
        snapshot = build_weekly_snapshot(
            context.application.bot_data["task_scheduler"],
            context.application.bot_data["usage_store"],
            context.application.bot_data["approvals"],
            context.application.bot_data["skill_library"],
            context.application.bot_data["api_catalog"],
        )
    await message.reply_text(format_weekly_snapshot(snapshot))


def _model_client(context: ContextTypes.DEFAULT_TYPE) -> ResourcePool:
    return context.application.bot_data["model_client"]


def _model_unavailable_message(context: ContextTypes.DEFAULT_TYPE) -> str:
    settings = context.application.bot_data.get("settings")
    if getattr(settings, "model_backend", "litellm") == "ollama":
        return (
            "Local Ollama is unavailable or the model is not installed. Start Ollama, "
            "run `ollama pull <OLLAMA_MODEL>`, then rerun `preflight`."
        )
    return "The AI service is temporarily unavailable. Please try again."


async def _queue_model_request(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    required: ApprovalRequired,
    user_text: str,
    classification: Classification,
) -> None:
    context.application.bot_data.setdefault("pending_model_requests", {})[
        required.request_id
    ] = (update.effective_user.id, user_text, classification)
    action_notice = (
        "This route may incur charges."
        if required.action in {"paid", "paid_sensitive_l2"}
        else "This request is classified L2-sensitive."
    )
    await update.effective_message.reply_text(
        f"{action_notice} Review the request and confirm with "
        f"/approve yes {required.request_id}, or deny with /approve no {required.request_id}. "
        "Approval expires after 15 minutes."
    )


def _owned_task(
    context: ContextTypes.DEFAULT_TYPE, task_id: str, user_id: int
) -> Any | None:
    scheduler: TaskScheduler = context.application.bot_data["task_scheduler"]
    return scheduler.get_task(task_id, owner_id=user_id)


async def _reply(message: Any, text: str) -> None:
    if message is not None:
        await message.reply_text(text)


def _command_text(message_text: str | None) -> str:
    if not message_text:
        return ""
    _command, separator, argument = message_text.partition(" ")
    return argument.strip() if separator else ""


def _is_allowed(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user = update.effective_user
    chat = getattr(update, "effective_chat", None)
    settings: Settings = context.application.bot_data["settings"]
    return (
        user is not None
        and user.id in settings.allowed_user_ids
        and (chat is None or chat.type == "private")
    )


def build_application(
    settings: Settings,
    model_client: ResourcePool,
    *,
    task_scheduler: TaskScheduler | None = None,
    approvals: ApprovalLedger | None = None,
    skill_library: SkillLibrary | None = None,
    usage_store: Any | None = None,
    api_catalog: ApiCatalog | None = None,
    report_service: WeeklyReportService | None = None,
) -> Application:
    application = Application.builder().token(settings.telegram_bot_token).build()
    application.bot_data["settings"] = settings
    application.bot_data["model_client"] = model_client
    application.bot_data["task_scheduler"] = task_scheduler
    application.bot_data["approvals"] = approvals
    application.bot_data["skill_library"] = skill_library
    application.bot_data["usage_store"] = usage_store
    application.bot_data["api_catalog"] = api_catalog
    application.bot_data["report_service"] = report_service
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("ask_sensitive", ask_sensitive))
    application.add_handler(CommandHandler("ask_internal", ask_internal))
    application.add_handler(CommandHandler("task", submit_task))
    application.add_handler(CommandHandler("task_status", task_status))
    application.add_handler(CommandHandler("task_result", task_result))
    application.add_handler(CommandHandler("task_cancel", cancel_task))
    application.add_handler(CommandHandler("pending", list_pending))
    application.add_handler(CommandHandler("approve", decide_approval))
    application.add_handler(CommandHandler("skill_feedback", skill_feedback))
    application.add_handler(CommandHandler("skills", list_skills))
    application.add_handler(CommandHandler("skill_add", add_skill))
    application.add_handler(CommandHandler("api_candidates", list_api_candidates))
    application.add_handler(
        CommandHandler("api_candidate_approve", approve_api_candidate)
    )
    application.add_handler(CommandHandler("undo", undo_skill))
    application.add_handler(CommandHandler("weekly_report", weekly_report))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, answer_text))
    return application
