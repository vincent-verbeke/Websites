"""Kubotics SQLAlchemy models package.

Importing any submodule of ``app.models`` runs this module first, which
registers ``app.models.needle`` on ``Base.metadata`` alongside the entities
models so ``Base.metadata.create_all`` (local DEBUG lifespan in app.main)
always creates ``needle_inbox`` too.
"""
from app.models.binance_executor import BinExecOrder, BinExecState
from app.models.ibkr import IbkrInstruction, IbkrMcpAuthState, IbkrMcpToken, IbkrPlanRun
from app.models.lead_followup import LeadFollowup, LeadFollowupLog
from app.models.mail_agent import MailMessage, MailWatchSender
from app.models.needle import NeedleInbox
from app.models.tasks import AgentOutput, DeviceSnapshotCache, InboundEvent, ScheduledTask

__all__ = [
    "AgentOutput",
    "BinExecOrder",
    "BinExecState",
    "DeviceSnapshotCache",
    "IbkrInstruction",
    "IbkrMcpAuthState",
    "IbkrMcpToken",
    "IbkrPlanRun",
    "InboundEvent",
    "LeadFollowup",
    "LeadFollowupLog",
    "MailMessage",
    "MailWatchSender",
    "NeedleInbox",
    "ScheduledTask",
]
