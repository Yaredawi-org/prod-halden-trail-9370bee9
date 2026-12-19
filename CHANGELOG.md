# Changelog

## v1 (2026-12-15)
- Initial implementation compiled from 4 discovery Q&As.
- Rules R001–R004 implemented.
- Event kinds: ticket.created, approval.decided, schedule.overdue_check, loan_overdue_check, hardware_approval_request, refund_request, policy_config_reload.
- Services: helpdesk_reply, helpdesk_note, helpdesk_set_status, assets_assign_loan, loans_list_active, teamchat_request_approval, teamchat_post.
- Virtual-time semantics, idempotency enforcement, approval workflows, persistent state.
