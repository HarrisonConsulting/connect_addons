# -*- coding: utf-8 -*-
from . import test_call
from . import test_channel
from . import test_recording
from . import test_recording_marks
from . import test_recording_carrier_delete
from . import test_settings
from . import test_transfer
from . import test_message
from . import test_message_media
from . import test_number_routing
from . import test_voicemail
from . import test_error_handling
from . import test_domain
from . import test_user
from . import test_dialer_suggestions
from . import test_tool_assignment
from . import test_campaign_tool
from . import test_reload_broadcast
from . import test_systray_tour
from . import test_single_line_freeze
from . import test_sync_safety
from . import test_ng_recording_media
from . import test_migration_model_references
from . import test_migration_recording_attachment
from . import test_migration_redaction_state
from . import test_elevenlabs_tool_auth
from . import test_js_bus_listener_cleanup
from . import test_ring_policy
from . import test_neutralize
from . import test_settings_screen
from . import test_core_assets
from . import test_js_imports
from . import test_presence_base
from . import test_phone_lines
from . import test_line_authority
from . import test_panel_recording_setting
from . import test_softphone_capabilities
from . import test_softphone_other_leg
from . import test_line_row
from . import test_phone_anchors
from . import test_line_call
from . import test_dial_suggestions
from . import test_call_state
from . import test_tool_rights
from . import test_message_log_tour
from . import test_sms_composer

from . import test_call_review
from . import test_partner_caller_candidates
from . import test_media_surfaces
from . import test_media_routes
from . import test_partner_buttons
from . import test_contact_install
from . import test_contact_faults
from . import test_contact_invariant
from . import test_contact_sms
from . import test_contact_revocation
from . import test_contact_ledger
from . import test_contact_register
from . import test_ai_call_gate
from . import test_licence_retired
from . import test_schema_residue
from . import test_card_guard
from . import test_card_guard_recording
from . import test_migration_card_guard
from . import test_card_detector_hook
from . import test_dashboard
from . import test_company_scope
from . import test_contact_documents
from . import test_bridge_upgrade
from . import test_call_outcome
from . import test_voicemail_recording_link
from . import test_carrier_contract
from . import test_carrier_source
from . import test_callback_url
from . import test_queue_programs
from .queue import (
    test_activity_icon,
    test_phase2_health,
    test_phase3_workflow,
    test_phase3_migration,
    test_phase3_observability,
    test_phase4_ewt,
    test_phase4_sl,
    test_phase4_callback_offer,
    test_phase4_schedule,
    test_phase4_last_agent,
    test_phase4_observability,
    test_phase5_email,
    test_phase5_migration,
    test_phase5_isolation,
    test_171_smes,
    test_call_filters,
    test_overflow,
)
from .campaign import (
    test_callout_contact,
    test_wizard,
)
from . import test_queue_ownership
from . import test_concurrency_retry
from . import test_routing_mixins
from . import test_routing_views
from . import test_cron_wake
from . import test_job_race
from . import test_callback_conflicts
from . import test_transcribe_button
