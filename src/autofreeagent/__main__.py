"""Run the Telegram bot using environment configuration."""

import asyncio
import logging
import signal

import httpx
from dotenv import load_dotenv

from autofreeagent.api_catalog import ApiCatalog
from autofreeagent.approvals import ApprovalLedger
from autofreeagent.bot import build_application
from autofreeagent.config import ConfigurationError, Settings
from autofreeagent.data_policy import DataRouter, ProviderPolicy
from autofreeagent.model_client import LiteLLMProxyClient
from autofreeagent.rate_limit import TokenBucket
from autofreeagent.reports import WeeklyReportService, build_weekly_snapshot
from autofreeagent.resource_pool import ResourcePool
from autofreeagent.sandbox import DockerSandboxExecutor
from autofreeagent.scheduler import TaskScheduler
from autofreeagent.skills import SkillLibrary
from autofreeagent.usage_store import UsageStore


def main() -> None:
    load_dotenv()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        settings = Settings.from_env()
    except ConfigurationError as exc:
        raise SystemExit(f"Configuration error: {exc}") from None
    run_bot(settings)


def run_bot(settings: Settings) -> None:
    async def run() -> None:
        usage_store = UsageStore(settings.usage_db_path)
        approvals = ApprovalLedger(settings.usage_db_path)
        skill_library = SkillLibrary(settings.usage_db_path, approvals)
        api_catalog = ApiCatalog(settings.usage_db_path)
        sandbox = DockerSandboxExecutor(
            settings.task_workspace_root,
            approvals,
            image=settings.sandbox_image,
            timeout_seconds=settings.task_timeout_seconds,
        )
        task_scheduler = TaskScheduler(
            sandbox,
            task_root=settings.task_workspace_root,
            max_concurrency=settings.max_concurrent_tasks,
            max_steps=settings.max_task_steps,
            timeout_seconds=settings.task_timeout_seconds,
            database_path=settings.usage_db_path,
        )
        report_service = WeeklyReportService(
            settings.usage_db_path,
            lambda: build_weekly_snapshot(
                task_scheduler,
                usage_store,
                approvals,
                skill_library,
                api_catalog,
            ),
            interval_seconds=settings.report_interval_seconds,
        )
        report_stop = asyncio.Event()
        report_task = asyncio.create_task(report_service.run_forever(report_stop))
        stop_event = asyncio.Event()
        original_signal_handlers = _install_shutdown_handlers(stop_event)
        try:
            async with httpx.AsyncClient() as http_client:
                proxy_client = LiteLLMProxyClient(settings, http_client)
                data_router = DataRouter(
                    approvals,
                    {
                        resource.source_id: ProviderPolicy(
                            provider_id=resource.source_id,
                            domain=resource.provider_domain or "",
                            training_policy=resource.training_policy,
                            verified=resource.policy_verified,
                            terms_url=resource.terms_url,
                            privacy_url=resource.privacy_url,
                            pricing_status=resource.pricing_status,
                            pricing_verified=resource.pricing_verified,
                            policy_reviewer=resource.policy_reviewer,
                            terms_reviewed_at=resource.terms_reviewed_at,
                            privacy_reviewed_at=resource.privacy_reviewed_at,
                            policy_evidence=resource.policy_evidence,
                            local=resource.local,
                        )
                        for resource in settings.resources
                    },
                )
                resource_pool = ResourcePool(
                    settings.resources,
                    proxy_client,
                    usage_store,
                    failure_threshold=settings.failure_threshold,
                    circuit_cooldown_seconds=settings.circuit_cooldown_seconds,
                    data_router=data_router,
                    token_buckets={
                        resource.source_id: TokenBucket(
                            settings.token_bucket_capacity,
                            settings.token_bucket_refill_per_second,
                        )
                        for resource in settings.resources
                    },
                )
                application = build_application(
                    settings,
                    resource_pool,
                    task_scheduler=task_scheduler,
                    approvals=approvals,
                    skill_library=skill_library,
                    usage_store=usage_store,
                    api_catalog=api_catalog,
                    report_service=report_service,
                )
                await application.initialize()
                try:
                    await application.updater.start_polling()
                    await application.start()
                    await stop_event.wait()
                finally:
                    if application.updater.running:
                        await application.updater.stop()
                    if application.running:
                        await application.stop()
                    await application.shutdown()
        finally:
            _restore_signal_handlers(original_signal_handlers)
            report_stop.set()
            await report_task
            report_service.close()
            await task_scheduler.shutdown()
            api_catalog.close()
            skill_library.close()
            approvals.close()
            usage_store.close()

    asyncio.run(run())


def _install_shutdown_handlers(
    stop_event: asyncio.Event,
) -> dict[int, signal.Handlers]:
    loop = asyncio.get_running_loop()
    previous: dict[int, signal.Handlers] = {}

    def request_shutdown(_signum: int, _frame: object) -> None:
        loop.call_soon_threadsafe(stop_event.set)

    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            previous[signum] = signal.signal(signum, request_shutdown)
        except (OSError, ValueError):
            continue
    return previous


def _restore_signal_handlers(previous: dict[int, signal.Handlers]) -> None:
    for signum, handler in previous.items():
        try:
            signal.signal(signum, handler)
        except (OSError, ValueError):
            continue


if __name__ == "__main__":
    main()
