from . import log_utils
from . import attempt
from . import channel
from . import exten
from . import number
# team must register before queue/agent/task so the Many2one back-refs
# (queue.team_id, task.team_id, task.original_team_id, agent.team_ids)
# resolve on first registry pass.
from . import team
from . import res_users
# Agent state machine must register before queue.py reads any agent.*
# model (Odoo loads in the order listed here).
from . import skill
from . import agent_activity
from . import agent_activity_log
from . import agent
from . import agent_queue
from . import agent_skill
from . import agent_channel_capacity
from . import queue
# Legacy `queue_entry` and `queue_agent` model imports removed.
# These were replaced by `connect.task` and `connect.agent.queue`;
# their tables are dropped by migrations/1.4.0/post-migrate.py and the
# uninstall_hook. Keeping the imports caused Odoo's _auto_init to recreate
# the tables on every load, undoing the destructive cleanup.
# task / reservation / dispatcher / metrics / health load order matters:
# dispatcher imports from agent (LOCK_NS); task and reservation depend
# on dispatcher being registered for the post-create hook to resolve
# env['connect.dispatcher'].
from . import queue_required_skill
# Workflow rule engine must register BEFORE task/dispatcher so the engine
# model is in the registry when dispatcher imports it; the Many2one
# queue.workflow_id resolves on first registry pass.
from . import workflow_rule
from . import workflow
from . import workflow_simulation
from . import task
from . import task_required_skill
from . import task_reservation
from . import dispatcher
from . import dispatcher_metric
from . import health
# Leaf models (sl_target, sl_alert, schedule, supervisor_audit) must
# register before queue extensions so their Many2one back-refs resolve.
# queue_ewt extends connect.queue; must load AFTER queue.py.
# last_agent extends connect.dispatcher; must load AFTER dispatcher.py.
from . import sl_target
from . import sl_alert
from . import schedule
from . import supervisor_audit
from . import queue_ewt
from . import last_agent
# Provider abstraction must register before channel handlers so the
# concrete handler models can inherit it.
from . import work_provider
# Multi-channel runtime: AbstractModel handler base must register first;
# concrete subclasses inherit. Conversation session + work binding are leaf
# models that reference connect.task.
from . import channel_handler
from . import channel_voice
from . import channel_chat
from . import channel_sms
from . import channel_email
from . import conversation_session
from . import work_binding
# Presence bridge — must load AFTER `connect` (parent module) so
# connect.user is in the registry before the _inherit override lands.
from . import connect_user
from . import hooks
