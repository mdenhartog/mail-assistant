"""Compose the agent: build every part from the settings and hand back a ``Runner``.

``build_runner`` takes what touches the outside world (database sessions, one shared HTTP client, the Gmail ports) as
arguments, so the whole agent can be run against fakes. ``serve`` supplies the real ones and holds the single-replica
lock for as long as the agent runs.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import signal
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

import httpx
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.adapters.gmail_apply import GmailApply
from app.adapters.gmail_build import GmailBuild
from app.adapters.gmail_label_delete import GmailLabelDelete
from app.adapters.gmail_read import GmailReader
from app.adapters.gmail_resort import GmailResort
from app.adapters.gmail_send import GmailSender
from app.adapters.judge_anthropic import AnthropicJudge
from app.adapters.telegram_inbox import TelegramInbox
from app.adapters.telegram_outbox import TelegramOutbox
from app.adapters.tip_anthropic import AnthropicTips
from app.adapters.token_store import TokenCipher, TokenDecryptError, TokenStore
from app.adapters.urgency_anthropic import AnthropicUrgency
from app.core.budget_pace import BUDGET_RESERVE, Purpose
from app.core.managed import ManagedSet
from app.db import repos
from app.db.engine import make_engine
from app.db.migrate import (
    ROLES,
    MigrationStepFailed,
    RuntimeRoleNotSafe,
    SchemaNotReady,
    check_schema,
    migrate_database,
    purge_database,
)
from app.db.pg_approval import PgApprovalStore, PgMoveBackRequests
from app.db.pg_budget import PgBudget
from app.db.pg_conversation import ConversationStore
from app.db.pg_label_cleanup import PgLabelCleanupStore
from app.db.pg_label_rename import PgRenameStore
from app.db.pg_list_notice import PgActionStore, PgListNoticeStore
from app.db.pg_list_sync import PgLabelBook, PgListSyncStore
from app.db.pg_overview_log import PgOverviewLog
from app.db.pg_policy_source import PgPolicySource
from app.db.pg_refile import PgRefileStore
from app.db.pg_resort import PgApplyStore, PgBuildStore, PgTipStore
from app.db.pg_security_events import PgSecurityEvents
from app.db.pg_series_notice import PgSeriesNoticeStore
from app.db.pg_settings_store import PgSettingsStore
from app.db.pg_store import PgStore
from app.db.pg_update_cursor import PgUpdateCursor
from app.db.pg_web_lock import PgWebLock
from app.db.pg_web_notice import PgWebNotice
from app.db.purge import SYSTEM_CLOCK
from app.runner import FailureNotice, Runner
from app.usecases.approval_notice import ApprovalNotice, PlanNoticeActions
from app.usecases.catchup import CatchUp
from app.usecases.code_alert import CodeAlert
from app.usecases.deliver_alerts import AlertDelivery
from app.usecases.dispatch import CommandRouter
from app.usecases.label_cleanup import CleanupGmail, LabelCleanup
from app.usecases.label_rename import LabelRename, RenameGmail
from app.usecases.list_notice import ListNotice, ListNoticeActions
from app.usecases.list_sync import LabelGmail, ListSync
from app.usecases.move_back import MoveBack
from app.usecases.overview import OverviewService
from app.usecases.plan_tips import PlanTips
from app.usecases.policy_notice import PolicyNotice
from app.usecases.refile_report import RefileReportService
from app.usecases.reply import ReplyService
from app.usecases.resort_apply import ResortApply
from app.usecases.resort_build import ResortBuild
from app.usecases.resort_notice import SeriesNotice, TelegramApplyNotifier
from app.usecases.settings_dialog import SettingsDialog
from app.usecases.snooze import SnoozeService
from app.usecases.telegram_actions import TelegramActions
from app.usecases.triage import TriagePipeline
from app.usecases.web_notice import WebNotice
from app.usecases.web_notice_actions import WebNoticeActions

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

    from app.adapters.gmail_read import FetchedMail
    from app.adapters.gmail_send import ConfirmedDraft
    from app.core.budget_pace import CallBudget
    from app.core.managed import ManagedLabel
    from app.db.purge import Clock
    from app.settings import MigrateSettings, Settings
    from app.usecases.list_sync import ManagedSink
    from app.usecases.resort_apply import ApplyMailbox
    from app.usecases.resort_build import BuildMailbox

logger = logging.getLogger(__name__)


HEARTBEAT = Path("/tmp/heartbeat")  # noqa: S108  # nosec B108 - the container's own tmpfs; the probe reads it
GMAIL_TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105  # nosec B105 - a public endpoint
GMAIL_SCOPES = (
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.modify",
)
EXIT_OK = 0
EXIT_NO_CONSENT = 3
EXIT_LOCKED = 4
EXIT_SCHEMA_NOT_READY = 5
EXIT_MIGRATION_FAILED = 6


class MailPorts:
    """What the use cases need from Gmail, in one object (reading and sending)."""

    def __init__(self, reader: GmailReader, sender: GmailSender) -> None:
        """Keep both halves."""
        self._reader = reader
        self._sender = sender

    def list_new(self, history_id: str | None) -> tuple[list[str], str]:
        """New inbox mail ids and the new position."""
        return self._reader.list_new(history_id)

    def list_unread_before(self, cutoff: datetime) -> list[str]:
        """Ids of unread inbox mails older than the cut-off, newest first."""
        return self._reader.list_unread_before(cutoff)

    def fetch(self, message_id: str) -> FetchedMail:
        """Headers and text of one mail."""
        return self._reader.fetch(message_id)

    def set_managed(self, managed: ManagedSet) -> None:
        """Use the managed labels of the moment for every label change."""
        self._reader.set_managed(managed)

    def ensure_label(self, label: ManagedLabel) -> str:
        """Id of the managed label, created or adopted when missing."""
        return self._reader.ensure_label(label)

    def file(self, message_id: str, label_id: str) -> str:
        """Add the managed label and take the mail out of the inbox; the id used comes back."""
        return self._reader.file(message_id, label_id)

    def add_label(self, message_id: str, label_id: str) -> str:
        """Add the extra label of a sender rule; the id used comes back."""
        return self._reader.add_label(message_id, label_id)

    def check_repliable(self, original: FetchedMail) -> None:
        """Refuse automatic, list and no-reply mail."""
        self._sender.check_repliable(original)

    def send_reply(self, original: FetchedMail, draft: ConfirmedDraft) -> str:
        """Send a confirmed reply."""
        return self._sender.send_reply(original, draft)


class SyncAndRenameGmail(LabelGmail, RenameGmail, Protocol):
    """The label adapter of the list sync and of the one-off rename (``GmailResort``): both run one after the other."""


def build_runner(  # noqa: PLR0913 - the outside world is injected, nothing is read from the environment
    settings: Settings,
    *,
    sessions: async_sessionmaker[AsyncSession],
    client: httpx.AsyncClient,
    mailbox: object,
    sender: object,
    labels: SyncAndRenameGmail,
    label_delete: CleanupGmail,
    build_mailbox: BuildMailbox,
    apply_mailbox: ApplyMailbox,
    own_address: str,
    heartbeat: Path,
    now: Callable[[], datetime],
    new_id: Callable[[], str] = lambda: str(uuid.uuid4()),
    new_token: Callable[[], str] = lambda: secrets.token_urlsafe(16),  # 22 characters: the notice's own Undo token
    managed_sinks: Sequence[ManagedSink] = (),
) -> Runner:
    """Wire the store, the adapters and the use cases into a runner.

    ``managed_sinks`` are the adapters that guard label writes or the listing (the mail ports, the plan build): the
    label sync and the label book hand them the managed labels each time they are read.
    """
    conversations = ConversationStore(sessions, now)  # the one: PgStore and the router judge expiry with this clock
    store = PgStore(sessions, conversations)
    outbox = TelegramOutbox(client, settings.telegram_bot_token, settings.telegram_allowed_chat_id)
    cursor = PgUpdateCursor(sessions)  # the last handled Telegram update; it survives a restart
    inbox = TelegramInbox(
        client,
        settings.telegram_bot_token,
        settings.telegram_allowed_user_id,
        settings.telegram_allowed_chat_id,
        cursor,
    )
    # One stored budget (ADR-0062). New mail may use all of it; everything else leaves the reserve.
    budget = PgBudget(sessions, settings.mailbox_id, settings.daily_model_budget)
    plan_budget = budget.share(Purpose.PLAN, floor=BUDGET_RESERVE)
    catchup_budget = budget.share(Purpose.CATCH_UP, floor=BUDGET_RESERVE)

    def judge(share: CallBudget) -> AnthropicJudge:
        return AnthropicJudge(client, settings.anthropic_api_key, settings.model_small, settings.model_large, share)

    urgency = AnthropicUrgency(
        client=client,
        api_key=settings.anthropic_api_key,
        model=settings.model_small,
        budget=budget.share(Purpose.NEW_MAIL, floor=BUDGET_RESERVE),
    )
    settings_store = PgSettingsStore(sessions)
    policy = PgPolicySource(settings_store, PolicyNotice(outbox))  # one per process: it holds the last good values
    snooze = SnoozeService(store, outbox, now, policy)
    reply = ReplyService(store, mailbox, sender, outbox, own_address=own_address, now=now, new_id=new_id)  # type: ignore[arg-type]
    router = CommandRouter(reply, snooze, store, outbox, conversations, cursor)
    router.register(
        SettingsDialog(settings_store, outbox, conversations, settings.telegram_allowed_user_id, now, policy.in_use)
    )
    web_notices = PgWebNotice(sessions)
    web_lock = PgWebLock(sessions, settings.mailbox_id)
    router.register_web_actions(
        WebNoticeActions(
            web_notices,
            web_lock,
            settings_store,
            outbox,
            chat_id=settings.telegram_allowed_chat_id,
            by=str(settings.telegram_allowed_user_id),
            now=now,
        )
    )
    list_store = PgListNoticeStore(sessions, settings.mailbox_id)
    list_actions = TelegramActions(PgActionStore(sessions, settings.mailbox_id), new_token)
    router.register_list_actions(
        ListNoticeActions(
            list_actions, list_store, web_lock, outbox, chat_id=settings.telegram_allowed_chat_id, now=now
        )
    )
    approvals = PgApprovalStore(sessions, settings.mailbox_id)
    approval_notice = ApprovalNotice(list_actions, approvals, outbox, chat_id=settings.telegram_allowed_chat_id)
    router.register_plan_actions(
        PlanNoticeActions(
            list_actions,
            approvals,
            PgMoveBackRequests(sessions, settings.mailbox_id),
            web_lock,
            outbox,
            chat_id=settings.telegram_allowed_chat_id,
            now=now,
        )
    )
    book = PgLabelBook(
        sessions,
        settings.mailbox_id,
        lambda: {label.id: label.name for label in labels.list_labels()},
        followers=managed_sinks,
    )  # one for triage and catch-up: the same managed labels, read from the same tables
    notifier = TelegramApplyNotifier(outbox, approval_notice, now=now)
    apply_store = PgApplyStore(sessions, settings.mailbox_id)
    return Runner(
        pipeline=TriagePipeline(
            mailbox,  # type: ignore[arg-type]
            judge(budget.share(Purpose.NEW_MAIL, floor=0)),
            store,
            FailureNotice(outbox),
            now,
            policy,
            settings.pinned_senders,
            urgency,
            book,
        ),
        catchup=CatchUp(
            mailbox,  # type: ignore[arg-type]
            judge(catchup_budget),
            store,
            FailureNotice(outbox),
            catchup_budget,
            now,
            policy,
            settings.pinned_senders,
            book,
        ),
        delivery=AlertDelivery(store, outbox, now, policy, hourly_cap=settings.alerts_per_hour),
        snooze=snooze,
        overview=OverviewService(store, PgOverviewLog(sessions), outbox, now, policy),
        web_notice=WebNotice(web_notices, outbox, new_token),
        code_alert=CodeAlert(PgSecurityEvents(sessions), web_lock, outbox),
        store=store,
        inbox=inbox,
        router=router,
        list_sync=ListSync(labels, PgListSyncStore(sessions, settings.mailbox_id), managed_sinks),
        label_rename=LabelRename(labels, PgRenameStore(sessions, settings.mailbox_id), outbox),
        label_cleanup=LabelCleanup(
            labels,
            label_delete,
            PgLabelCleanupStore(sessions, settings.mailbox_id),
            outbox,
            now=now,
            cycle=timedelta(seconds=settings.poll_interval_seconds),
        ),
        list_notice=ListNotice(list_store, outbox, list_actions, chat_id=settings.telegram_allowed_chat_id),
        approval_notice=approval_notice,
        resort_build=ResortBuild(
            mailbox=build_mailbox,
            judge=judge(plan_budget),
            store=PgBuildStore(sessions, settings.mailbox_id),
            tips=PlanTips(
                model=AnthropicTips(
                    client=client,
                    api_key=settings.anthropic_api_key,
                    model=settings.model_small,
                    budget=plan_budget,
                ),
                store=PgTipStore(sessions, settings.mailbox_id),
            ),
            budget=plan_budget,
            now=now,
            pinned=settings.pinned_senders,
            cap=settings.plan_cap,
        ),
        series_notice=SeriesNotice(PgSeriesNoticeStore(sessions, settings.mailbox_id), outbox),
        resort_apply=ResortApply(
            mailbox=apply_mailbox,
            store=apply_store,
            lock=web_lock,
            notifier=notifier,
            now=now,
            pinned=settings.pinned_senders,
        ),
        move_back=MoveBack(
            mailbox=apply_mailbox,
            store=apply_store,
            lock=web_lock,
            notifier=notifier,
        ),
        refile_report=RefileReportService(
            PgRefileStore(sessions, settings.mailbox_id),
            apply_mailbox,  # label names and fetch (None for a deleted mail) are what the report needs
            now=now,
            max_checked=settings.refile_report_cap,
        ),
        refile_report_hour=settings.refile_report_hour,
        list_sync_seconds=settings.list_sync_interval_seconds,
        resort_apply_seconds=settings.apply_poll_seconds,
        heartbeat=heartbeat,
        interval_seconds=settings.poll_interval_seconds,
        now=now,
    )


def _utc_now() -> datetime:
    return datetime.now(UTC)


async def verify_schema(engine: AsyncEngine) -> int | None:
    """The agent's readiness check: None when the schema is at the expected head, else the exit code to stop with."""
    try:
        await check_schema(engine)
    except SchemaNotReady as error:
        logger.error("%s", error)  # the message holds revisions only, a traceback adds nothing
        return EXIT_SCHEMA_NOT_READY
    return None


async def migrate(settings: MigrateSettings) -> int:
    """The migrate command: schema, runtime role and grants, as the owner role. Returns an exit code."""
    try:
        passwords = {role.name: getattr(settings, role.password_setting).get_secret_value() for role in ROLES}
        await migrate_database(
            settings.database_owner_url.get_secret_value(),
            passwords,
            settings.database_tls,
            archive_label=settings.archive_label,
        )
    except (RuntimeRoleNotSafe, MigrationStepFailed) as error:
        logger.error("migration failed: %s", error)  # names the role or the step only, never a password or a URL
        return EXIT_MIGRATION_FAILED
    except Exception as error:  # whatever failed, the job must end non-zero without echoing a value
        logger.error("migration failed: %s", type(error).__name__)  # no traceback: it may carry the URL
        return EXIT_MIGRATION_FAILED
    logger.info("migration finished; the database is at the head this build expects")
    return EXIT_OK


async def purge(settings: MigrateSettings, clock: Clock = SYSTEM_CLOCK) -> int:
    """The purge command: the retention purge alone, as the owner role. Returns an exit code."""
    try:
        await purge_database(settings.database_owner_url.get_secret_value(), settings.database_tls, clock)
    except Exception as error:  # whatever failed, the command must end non-zero without echoing a value
        logger.error("purge failed: %s", type(error).__name__)  # no traceback: it may carry the URL
        return EXIT_MIGRATION_FAILED
    return EXIT_OK


class TokenLoader(Protocol):
    """What ``serve`` needs from the token store."""

    async def load(self) -> str | None:
        """The stored refresh token, or ``None``."""
        ...


async def load_token_or_stop(store: TokenLoader) -> str | int:
    """The stored refresh token, or the exit code to stop with (3) when there is none or it cannot be decrypted."""
    try:
        token = await store.load()
    except TokenDecryptError:
        # No traceback and no detail: a key or a token must never reach the log.
        logger.error(
            "the stored Gmail token cannot be decrypted with the current TOKEN_ENCRYPTION_KEY: "
            "run node scripts/local-stack.mjs consent"
        )
        return EXIT_NO_CONSENT
    if token is None:
        logger.error("no Google consent stored; after the migrate job has run, run: python -m app.consent")
        return EXIT_NO_CONSENT
    return token


async def serve(settings: Settings) -> int:  # pragma: no cover - needs the real Google, Telegram and database
    """Run the agent until it is told to stop. Returns an exit code."""
    from google.oauth2.credentials import Credentials  # noqa: PLC0415
    from googleapiclient.discovery import build  # noqa: PLC0415

    engine = make_engine(settings.database_url.get_secret_value(), settings.database_tls)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.connect() as lock_connection:
        if not await repos.try_lock(lock_connection):
            logger.error("another copy of the agent holds the lock; exiting")
            return EXIT_LOCKED
        not_ready = await verify_schema(engine)  # the migrate job owns the schema; the agent only checks it
        if not_ready is not None:
            return not_ready
        loaded = await load_token_or_stop(TokenStore(sessions, TokenCipher(settings.token_encryption_key)))
        if isinstance(loaded, int):
            return loaded
        refresh_token = loaded
        credentials = Credentials(  # type: ignore[no-untyped-call]
            None,
            refresh_token=refresh_token,
            token_uri=GMAIL_TOKEN_URL,
            client_id=settings.google_client_id,
            client_secret=settings.google_client_secret.get_secret_value(),
            scopes=list(GMAIL_SCOPES),
        )
        service = build("gmail", "v1", credentials=credentials, cache_discovery=False)
        address = str(service.users().getProfile(userId="me").execute()["emailAddress"])
        ports = MailPorts(GmailReader(service), GmailSender(service))
        build = GmailBuild(service)
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for name in ("SIGINT", "SIGTERM"):
            if hasattr(signal, name):
                loop.add_signal_handler(getattr(signal, name), stop.set)
        async with httpx.AsyncClient(timeout=httpx.Timeout(60.0)) as client:
            runner = build_runner(
                settings,
                sessions=sessions,
                client=client,
                mailbox=ports,
                sender=ports,
                labels=GmailResort(service, ManagedSet(())),  # the sync and the label book fill the managed set
                label_delete=GmailLabelDelete(service),  # the only place that deletes a label
                build_mailbox=build,
                apply_mailbox=GmailApply(service, ManagedSet(())),
                managed_sinks=(ports, build),
                own_address=address,
                heartbeat=HEARTBEAT,
                now=_utc_now,
            )
            await PgApprovalStore(sessions, settings.mailbox_id).write_config(
                threshold=settings.apply_threshold, delay_minutes=settings.apply_delay_minutes
            )
            logger.info("mail-triage started")
            await runner.run(stop)
        await repos.release_lock(lock_connection)
    await engine.dispose()
    return EXIT_OK
