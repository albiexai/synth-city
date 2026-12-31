export const manifest = [
  {
    "name": "synth_city_ack_continuation",
    "description": "Acknowledge and activate one delivered continuation revision.",
    "inputSchema": {
      "properties": {
        "work_item_id": {
          "title": "Work Item Id",
          "type": "integer"
        },
        "revision": {
          "title": "Revision",
          "type": "integer"
        },
        "dispatch_nonce": {
          "title": "Dispatch Nonce",
          "type": "string"
        },
        "lease_token": {
          "title": "Lease Token",
          "type": "string"
        }
      },
      "required": [
        "work_item_id",
        "revision",
        "dispatch_nonce",
        "lease_token"
      ],
      "title": "synth_city_ack_continuationArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_ack_message",
    "description": "Acknowledge a message. Acking an answer to your context request closes it; acking\n    a handoff addressed to you accepts and closes the handoff.",
    "inputSchema": {
      "properties": {
        "message_id": {
          "title": "Message Id",
          "type": "integer"
        }
      },
      "required": [
        "message_id"
      ],
      "title": "synth_city_ack_messageArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_approve_work_item",
    "description": "Approve or reject a normalized initial-plan request as its designated Leader.\n\n    Pass approval_request_id from synth_city_request_work_item_approval. A rejection opens\n    the next round automatically when one remains. To reroute a pending plan, reject it\n    with reassign_to_slot_id set to an eligible slot. The target accepts the handoff\n    before submitting its own plan.\n    ",
    "inputSchema": {
      "properties": {
        "work_item_id": {
          "title": "Work Item Id",
          "type": "integer"
        },
        "dispatch_nonce": {
          "title": "Dispatch Nonce",
          "type": "string"
        },
        "decision": {
          "title": "Decision",
          "type": "string"
        },
        "reason": {
          "title": "Reason",
          "type": "string"
        },
        "approval_request_id": {
          "title": "Approval Request Id",
          "type": "integer"
        },
        "reassign_to_slot_id": {
          "anyOf": [
            {
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Reassign To Slot Id"
        }
      },
      "required": [
        "work_item_id",
        "dispatch_nonce",
        "decision",
        "reason",
        "approval_request_id"
      ],
      "title": "synth_city_approve_work_itemArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_attach_image_to_bridge_session",
    "description": "Upload a local image file to an Agent Bridge tmux session, paste the\n    generated image-path prompt, and optionally submit it. target is the\n    tmux target from Agent Bridge, such as \"repo-1234:0.0\". file_path must\n    point to an image readable by this trusted MCP server process.",
    "inputSchema": {
      "properties": {
        "target": {
          "title": "Target",
          "type": "string"
        },
        "file_path": {
          "title": "File Path",
          "type": "string"
        },
        "submit": {
          "default": false,
          "title": "Submit",
          "type": "boolean"
        },
        "prompt": {
          "default": "",
          "title": "Prompt",
          "type": "string"
        }
      },
      "required": [
        "target",
        "file_path"
      ],
      "title": "synth_city_attach_image_to_bridge_sessionArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_check_inbox",
    "description": "Read your Agent Mail inbox, including messages, context requests, handoffs, and\n    answers. Member inbox reads mark messages as read. Managed Supervisors read the\n    external actor inbox, which has no unread-only filter.",
    "inputSchema": {
      "properties": {
        "unread_only": {
          "default": true,
          "title": "Unread Only",
          "type": "boolean"
        },
        "limit": {
          "default": 20,
          "title": "Limit",
          "type": "integer"
        }
      },
      "title": "synth_city_check_inboxArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_claim_confirmation",
    "description": "Claim the owner's yes once, right before you act. A refusal means: do not act.\n\n    Only a managed Supervisor can call this, from its own terminal. request_reference is the reference of your\n    confirmation_request. The answer has the exact action and target: do only that, once. A yes can be claimed for 30\n    minutes. If the outcome is unknown, do not act; call again.\n    ",
    "inputSchema": {
      "properties": {
        "request_reference": {
          "title": "Request Reference",
          "type": "string"
        }
      },
      "required": [
        "request_reference"
      ],
      "title": "synth_city_claim_confirmationArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_create_handoff",
    "description": "Hand work over to another Agent Mail participant with a summary, touched files, and next\n    steps. The recipient acknowledges it to accept the handoff.",
    "inputSchema": {
      "properties": {
        "to_member_id": {
          "title": "To Member Id",
          "type": "integer"
        },
        "summary": {
          "title": "Summary",
          "type": "string"
        },
        "files": {
          "anyOf": [
            {
              "items": {
                "type": "string"
              },
              "type": "array"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Files"
        },
        "next_steps": {
          "anyOf": [
            {
              "items": {
                "type": "string"
              },
              "type": "array"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Next Steps"
        }
      },
      "required": [
        "to_member_id",
        "summary"
      ],
      "title": "synth_city_create_handoffArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_create_team",
    "description": "Team creation is a Director action. Create teams from the UI or operator API.\n\n    parent_issue_url is an HTTPS GitHub issue URL.\n\n    Valid providers: claude-code, codex-cli, copilot-cli, opencode-cli.\n    Common slot fields: display_name, provider, repo_path, role, charter,\n    ui_color, launch_mode, launch_options. ui_color values: blue, purple,\n    green, amber, red, cyan, slate. Provider launch modes/options:\n    - claude-code: modes plain/worktree/resume; launch_options\n      skip_permissions, platform, aws_region, aws_profile, bedrock_model,\n      prompt, session_id, project_folder, worktree_name.\n    - codex-cli: modes plain/resume/fork; launch_options model, profile,\n      profile_v2, sandbox, approval_policy, search, no_alt_screen,\n      dangerously_bypass_approvals_and_sandbox, use_last, session_id,\n      platform, aws_region, aws_profile, bedrock_model, reasoning_effort,\n      prompt. reasoning_effort: low/medium/high/xhigh.\n    - copilot-cli: modes plain/resume; launch_options model, agent,\n      context_tier, reasoning_effort, plan, remote, allow_all, no_ask_user,\n      skip_permissions, dangerously_bypass_approvals_and_sandbox, use_last,\n      session_id, prompt. reasoning_effort: none/low/medium/high/xhigh/max;\n      context_tier: default/long_context. Bedrock launch options are not\n      supported for copilot-cli.\n    - opencode-cli (OpenCode 2): modes plain/resume; launch_options model\n      (provider/model with an optional #variant), agent (default agent),\n      skip_permissions (--auto), session_id (ses\u2026), platform, aws_region,\n      aws_profile, prompt. A first launch saves an exact ses\u2026 session id;\n      --continue (use_last) and reasoning_effort are not supported. On\n      Bedrock the model must be amazon-bedrock/\u2026.\n    Eligible Mail sessions can use synth_city_plan_team_launch to prepare a plan.\n    ",
    "inputSchema": {
      "properties": {
        "name": {
          "title": "Name",
          "type": "string"
        },
        "description": {
          "default": "",
          "title": "Description",
          "type": "string"
        },
        "slots": {
          "anyOf": [
            {
              "items": {
                "additionalProperties": true,
                "type": "object"
              },
              "type": "array"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Slots"
        },
        "parent_issue_url": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Parent Issue Url"
        }
      },
      "required": [
        "name"
      ],
      "title": "synth_city_create_teamArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_decide_continuation",
    "description": "Approve or reject one explicit continuation authority request.",
    "inputSchema": {
      "properties": {
        "approval_request_id": {
          "title": "Approval Request Id",
          "type": "integer"
        },
        "work_item_id": {
          "title": "Work Item Id",
          "type": "integer"
        },
        "dispatch_nonce": {
          "title": "Dispatch Nonce",
          "type": "string"
        },
        "decision": {
          "title": "Decision",
          "type": "string"
        },
        "reason": {
          "title": "Reason",
          "type": "string"
        }
      },
      "required": [
        "approval_request_id",
        "work_item_id",
        "dispatch_nonce",
        "decision",
        "reason"
      ],
      "title": "synth_city_decide_continuationArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_end_submitted_revision",
    "description": "Current Leader settles a current independent negative review and stops the revision.\n\n    Further source work needs a fresh bounded amendment, approval and owner acknowledgement.\n    This decision does not approve source, merge, retry or release the workspace.\n    ",
    "inputSchema": {
      "properties": {
        "work_item_id": {
          "title": "Work Item Id",
          "type": "integer"
        },
        "review_id": {
          "title": "Review Id",
          "type": "integer"
        },
        "dispatch_nonce": {
          "title": "Dispatch Nonce",
          "type": "string"
        },
        "reason": {
          "title": "Reason",
          "type": "string"
        }
      },
      "required": [
        "work_item_id",
        "review_id",
        "dispatch_nonce",
        "reason"
      ],
      "title": "synth_city_end_submitted_revisionArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_extend_effort_limit",
    "description": "Leader only: extend a work item's effort limit, and extend again up to the scope ceiling.\n\n    The scope sets the minutes and percentage bounds for one step. The default is the smaller of 30 minutes and\n    25 percent of the original limit. The limit plus all extensions must stay within the scope ceiling\n    (max_item_effort_minutes). An extension beyond the ceiling is refused with\n    extension_exceeds_ceiling and notifies the Supervisor once per attempt, because beyond the ceiling the Supervisor\n    decides. The item's effort shows the room left as extension_cap_minutes.\n\n    The limit and its ledger are advisory elapsed working time from the system, not the owner's reported active\n    effort. The extension changes no expiry, nonce, lease or status. The owner asks for it by Mail.\n    Reaching the limit stops nothing. minutes means that many more working minutes from now: time already past\n    the limit is added to the step, within the same ceiling.\n\n    expected_extension_minutes is the extension total you saw in the item's effort (0 before any extension). A call\n    whose total is no longer the recorded one is refused with effort_extension_total_changed and grants nothing, so a\n    repeated call never extends twice. evidence is the work so far that supports the extension; it is recorded with\n    the reason.\n    ",
    "inputSchema": {
      "properties": {
        "work_item_id": {
          "title": "Work Item Id",
          "type": "integer"
        },
        "dispatch_nonce": {
          "title": "Dispatch Nonce",
          "type": "string"
        },
        "minutes": {
          "title": "Minutes",
          "type": "integer"
        },
        "reason": {
          "title": "Reason",
          "type": "string"
        },
        "expected_extension_minutes": {
          "title": "Expected Extension Minutes",
          "type": "integer"
        },
        "evidence": {
          "title": "Evidence",
          "type": "string"
        }
      },
      "required": [
        "work_item_id",
        "dispatch_nonce",
        "minutes",
        "reason",
        "expected_extension_minutes",
        "evidence"
      ],
      "title": "synth_city_extend_effort_limitArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_get_backlog_coordination",
    "description": "Current Leader: read the assigned backlog, observations and request version.\n\n    Reconcile reviewed milestone gates and already-landed fixes even for\n    issues without a dispatch-ready label. While ON, this read returns a short-lived\n    snapshot_token for publishing a current assessment without another notification.\n    Read again immediately before reporting; keep the token private. OFF/HOLD reads\n    grant no publication challenge. This tool grants no implementation authority.\n    ",
    "inputSchema": {
      "properties": {
        "scope_id": {
          "title": "Scope Id",
          "type": "integer"
        }
      },
      "required": [
        "scope_id"
      ],
      "title": "synth_city_get_backlog_coordinationArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_get_operator_action_contexts",
    "description": "Read current requests and issue instruction templates. This grants no authority.\n\n    The Leader must publish completed templates near the start of each main\n    GitHub issue. Use the returned section markers. Fill every WRITE_ placeholder.\n    State the reason, responsible person, exact steps, evidence and completion\n    condition. Use a UTC update time. Keep existing content and other scopes.\n    Use existing authorized GitHub access. Never copy tokens, leases, nonces,\n    private paths, prompts or raw logs into GitHub. The read does not write to\n    GitHub, retry work, release a lease, approve a plan or merge a PR.\n    Missing or stale instructions appear as Action details pending in Synth City.\n    ",
    "inputSchema": {
      "properties": {
        "preset_id": {
          "title": "Preset Id",
          "type": "integer"
        }
      },
      "required": [
        "preset_id"
      ],
      "title": "synth_city_get_operator_action_contextsArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_get_review_binding",
    "description": "Assigned reviewer reads the binding needed to record a head or revision review for one item (#999).\n\n    Allowed for the team's current verifier, or the reviewer named on the item's required-check watch for the\n    PR's exact current head. Returns work_item_id, pr_number, dispatch_nonce, active_scope_revision, and\n    the optional current first-plan path comparison for the observed PR head and base.\n    review_link_prefix is the start of the link that a verdict accepts. The id of your review follows it.\n    Also returns the scope's review causes and recent findings with outstanding correction evidence.\n    The nonce is private: use it only in synth_city_record_head_review or synth_city_record_revision_review,\n    and never publish it.\n    ",
    "inputSchema": {
      "properties": {
        "work_item_id": {
          "title": "Work Item Id",
          "type": "integer"
        }
      },
      "required": [
        "work_item_id"
      ],
      "title": "synth_city_get_review_bindingArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_get_team_summary",
    "description": "Read a team's outcome, parent link, existing attention signals, effort total and next actors.\n\n    For a PR's final hold check, pass its tracked work_item_id. Attention and human actions then keep\n    only that item and unbound signals. Team coverage, HOLD, and native waiting signals still apply.\n    Scoped reads ask to bypass the cache by default. Set force=True to ask on any read; the server\n    allows one forced observation per team per ten seconds. Check the returned observation timestamp.\n    Unknown or incomplete observations keep the total Unknown. This read grants no execution authority.\n    ",
    "inputSchema": {
      "properties": {
        "preset_id": {
          "title": "Preset Id",
          "type": "integer"
        },
        "work_item_id": {
          "anyOf": [
            {
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Work Item Id"
        },
        "force": {
          "anyOf": [
            {
              "type": "boolean"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Force"
        }
      },
      "required": [
        "preset_id"
      ],
      "title": "synth_city_get_team_summaryArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_get_work_item_context",
    "description": "Claim the current owner's continuation context, including the persisted\n    branch, approval round, workspace, and lease capability after a handoff or\n    session restart.\n\n    Set leader_release=True for a read-only Leader context on a terminal item.\n    Use the returned workspace_id and leased_at as expected_leased_at for\n    synth_city_leader_release_workspace.\n    ",
    "inputSchema": {
      "properties": {
        "work_item_id": {
          "title": "Work Item Id",
          "type": "integer"
        },
        "leader_release": {
          "default": false,
          "title": "Leader Release",
          "type": "boolean"
        }
      },
      "required": [
        "work_item_id"
      ],
      "title": "synth_city_get_work_item_contextArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_launch_team",
    "description": "Team launch is a Director action. Launch from the UI or operator API.\n\n    Eligible Mail sessions can call synth_city_plan_team_launch to prepare a\n    plan for the Director to review. The server refuses an Agent Mail launch.\n    ",
    "inputSchema": {
      "properties": {
        "preset_id": {
          "title": "Preset Id",
          "type": "integer"
        },
        "confirm_plan_hash": {
          "default": "",
          "title": "Confirm Plan Hash",
          "type": "string"
        },
        "reuse_existing": {
          "default": true,
          "title": "Reuse Existing",
          "type": "boolean"
        },
        "slot_ids": {
          "anyOf": [
            {
              "items": {
                "type": "integer"
              },
              "type": "array"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Slot Ids"
        },
        "force_without_plan": {
          "default": false,
          "title": "Force Without Plan",
          "type": "boolean"
        }
      },
      "required": [
        "preset_id"
      ],
      "title": "synth_city_launch_teamArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_leader_cancel_revision",
    "description": "Current Leader cancels one active or submitted revision with every operator guard.\n\n    Replays with the same operation_id are safe; a different request under the same id is refused.\n    One audit fact and one notice to the bound Supervisor are written. This changes no policy or\n    limit and does not approve, retry, release a lease or merge.\n    ",
    "inputSchema": {
      "properties": {
        "work_item_id": {
          "title": "Work Item Id",
          "type": "integer"
        },
        "revision_number": {
          "title": "Revision Number",
          "type": "integer"
        },
        "dispatch_nonce": {
          "title": "Dispatch Nonce",
          "type": "string"
        },
        "operation_id": {
          "title": "Operation Id",
          "type": "string"
        },
        "reason": {
          "title": "Reason",
          "type": "string"
        }
      },
      "required": [
        "work_item_id",
        "revision_number",
        "dispatch_nonce",
        "operation_id",
        "reason"
      ],
      "title": "synth_city_leader_cancel_revisionArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_leader_end_stopped",
    "description": "Current Leader ends one stopped work item and safely releases any clean workspace.\n\n    Read dispatch_generation and active_scope_revision from list_work_items. Use null generation only if the\n    item has none. Supply a target milestone for deferred or the delivering PR number for superseded.\n    A matching operation_id replay is safe. HOLD, a changed attempt or an unsafe lease refuses the action.\n    ",
    "inputSchema": {
      "properties": {
        "work_item_id": {
          "title": "Work Item Id",
          "type": "integer"
        },
        "expected_dispatch_generation": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Expected Dispatch Generation"
        },
        "expected_scope_revision": {
          "title": "Expected Scope Revision",
          "type": "integer"
        },
        "operation_id": {
          "title": "Operation Id",
          "type": "string"
        },
        "outcome": {
          "enum": [
            "deferred",
            "superseded"
          ],
          "title": "Outcome",
          "type": "string"
        },
        "reason": {
          "title": "Reason",
          "type": "string"
        },
        "target_milestone": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Target Milestone"
        },
        "superseding_pr_number": {
          "anyOf": [
            {
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Superseding Pr Number"
        }
      },
      "required": [
        "work_item_id",
        "expected_dispatch_generation",
        "expected_scope_revision",
        "operation_id",
        "outcome",
        "reason"
      ],
      "title": "synth_city_leader_end_stoppedArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_leader_finalize_merged",
    "description": "Current Leader records a merged PR the poll could not settle, from fresh evidence.\n\n    Call with dry_run true (the default) for the evidence and its digest. Then call with dry_run false,\n    the digest, an operation_id and a reason. It performs no merge and releases nothing. Replay-safe;\n    one notice to the bound Supervisor.\n    ",
    "inputSchema": {
      "properties": {
        "work_item_id": {
          "title": "Work Item Id",
          "type": "integer"
        },
        "operation_id": {
          "default": "",
          "title": "Operation Id",
          "type": "string"
        },
        "expected_context_sha256": {
          "default": "",
          "title": "Expected Context Sha256",
          "type": "string"
        },
        "reason": {
          "default": "",
          "title": "Reason",
          "type": "string"
        },
        "dry_run": {
          "default": true,
          "title": "Dry Run",
          "type": "boolean"
        }
      },
      "required": [
        "work_item_id"
      ],
      "title": "synth_city_leader_finalize_mergedArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_leader_release_workspace",
    "description": "Current Leader releases a CLEAN workspace of a terminal item.\n\n    Read workspace_id and leased_at with synth_city_get_work_item_context(leader_release=True).\n    Refused when the tree is dirty, has unpushed commits or cannot be inspected, when the item is not\n    terminal, or when the lease changed. Dirty or unknown state is operator-only. One notice to the\n    bound Supervisor; replay-safe.\n    ",
    "inputSchema": {
      "properties": {
        "work_item_id": {
          "title": "Work Item Id",
          "type": "integer"
        },
        "workspace_id": {
          "title": "Workspace Id",
          "type": "integer"
        },
        "expected_leased_at": {
          "title": "Expected Leased At",
          "type": "string"
        },
        "operation_id": {
          "title": "Operation Id",
          "type": "string"
        },
        "reason": {
          "title": "Reason",
          "type": "string"
        }
      },
      "required": [
        "work_item_id",
        "workspace_id",
        "expected_leased_at",
        "operation_id",
        "reason"
      ],
      "title": "synth_city_leader_release_workspaceArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_list_bridge_attachments",
    "description": "List recent image attachments for an Agent Bridge tmux target.",
    "inputSchema": {
      "properties": {
        "target": {
          "title": "Target",
          "type": "string"
        }
      },
      "required": [
        "target"
      ],
      "title": "synth_city_list_bridge_attachmentsArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_list_campaign_design_reviews",
    "description": "List current campaign feature reviews for an independent verifier.\n\n    Use the repository's integration branch and preview instructions. If no recipe is set,\n    follow the repository's own instructions. Run the preview separately from this tool.\n    ",
    "inputSchema": {
      "properties": {},
      "title": "synth_city_list_campaign_design_reviewsArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_list_scope_revisions",
    "description": "List safe continuation authority history for one work item.",
    "inputSchema": {
      "properties": {
        "work_item_id": {
          "title": "Work Item Id",
          "type": "integer"
        }
      },
      "required": [
        "work_item_id"
      ],
      "title": "synth_city_list_scope_revisionsArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_list_team",
    "description": "List all local Agent Mail participants Albiex Synth City knows about, including member\n    ids, display names, roles, repos, team slots, charters, and live statuses.",
    "inputSchema": {
      "properties": {},
      "title": "synth_city_list_teamArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_list_teams",
    "description": "List saved Albiex Synth City Agent Team presets. Returns preset ids, names,\n    descriptions, and slots with launch options and validation warnings.",
    "inputSchema": {
      "properties": {},
      "title": "synth_city_list_teamsArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_list_work_items",
    "description": "Leader-only: list this team's work items, their state and what they wait for.\n\n    Defaults to escalated items (pass status=\"\" for all). ``dependencies`` says\n    what holds an item, or that a stopped item can be retried.\n    ",
    "inputSchema": {
      "properties": {
        "status": {
          "default": "escalated",
          "title": "Status",
          "type": "string"
        },
        "limit": {
          "default": 100,
          "title": "Limit",
          "type": "integer"
        }
      },
      "title": "synth_city_list_work_itemsArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_mark_maintainer_message_read",
    "description": "Mark a maintainer message as read for a team you supervise.",
    "inputSchema": {
      "properties": {
        "team_id": {
          "title": "Team Id",
          "type": "integer"
        },
        "message_id": {
          "title": "Message Id",
          "type": "integer"
        }
      },
      "required": [
        "team_id",
        "message_id"
      ],
      "title": "synth_city_mark_maintainer_message_readArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_paste_bridge_attachment",
    "description": "Paste an existing Agent Bridge attachment prompt into a tmux session,\n    optionally submitting it with Enter.",
    "inputSchema": {
      "properties": {
        "target": {
          "title": "Target",
          "type": "string"
        },
        "attachment_id": {
          "title": "Attachment Id",
          "type": "integer"
        },
        "submit": {
          "default": false,
          "title": "Submit",
          "type": "boolean"
        }
      },
      "required": [
        "target",
        "attachment_id"
      ],
      "title": "synth_city_paste_bridge_attachmentArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_plan_team_launch",
    "description": "Prepare an Agent Team launch plan and return its plan_hash.\n\n    An eligible Mail session can plan. A Director reviews the plan and launches\n    from the UI or operator API. Disabled slots and forced respawn require an operator.\n    ",
    "inputSchema": {
      "properties": {
        "preset_id": {
          "title": "Preset Id",
          "type": "integer"
        },
        "reuse_existing": {
          "default": true,
          "title": "Reuse Existing",
          "type": "boolean"
        },
        "slot_ids": {
          "anyOf": [
            {
              "items": {
                "type": "integer"
              },
              "type": "array"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Slot Ids"
        },
        "include_disabled": {
          "default": false,
          "title": "Include Disabled",
          "type": "boolean"
        }
      },
      "required": [
        "preset_id"
      ],
      "title": "synth_city_plan_team_launchArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_preflight_request",
    "description": "Check a request before you submit it. Nothing is created, sent or changed.\n\n    kind is initial_plan (summary and plan_metadata), scope_amendment or continuation (the same\n    fields as synth_city_request_scope_amendment and synth_city_request_continuation). Returns\n    passed, problems and warnings. Each problem has a code, a field and a message; every problem\n    is listed at once. estimate_active_minutes is optional: a number of minutes, or an object\n    with high and optionally low. It is checked against the current authority window and is not\n    stored. Only the item's owner may ask. A request that passes is not refused for these rules.\n    ",
    "inputSchema": {
      "properties": {
        "kind": {
          "title": "Kind",
          "type": "string"
        },
        "work_item_id": {
          "title": "Work Item Id",
          "type": "integer"
        },
        "dispatch_nonce": {
          "title": "Dispatch Nonce",
          "type": "string"
        },
        "summary": {
          "default": "",
          "title": "Summary",
          "type": "string"
        },
        "plan_metadata": {
          "anyOf": [
            {
              "additionalProperties": true,
              "type": "object"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Plan Metadata"
        },
        "phase": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Phase"
        },
        "execution_target": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Execution Target"
        },
        "allowed_paths": {
          "anyOf": [
            {
              "items": {
                "type": "string"
              },
              "type": "array"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Allowed Paths"
        },
        "allowed_actions": {
          "anyOf": [
            {
              "items": {
                "type": "string"
              },
              "type": "array"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Allowed Actions"
        },
        "allowed_commands": {
          "anyOf": [
            {
              "items": {
                "type": "string"
              },
              "type": "array"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Allowed Commands"
        },
        "prohibited_actions": {
          "anyOf": [
            {
              "items": {
                "type": "string"
              },
              "type": "array"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Prohibited Actions"
        },
        "max_failed_heads": {
          "anyOf": [
            {
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Max Failed Heads"
        },
        "tool_fallbacks": {
          "anyOf": [
            {
              "additionalProperties": true,
              "type": "object"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Tool Fallbacks"
        },
        "estimate_active_minutes": {
          "anyOf": [
            {},
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Estimate Active Minutes"
        },
        "lease_token": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Lease Token"
        }
      },
      "required": [
        "kind",
        "work_item_id",
        "dispatch_nonce"
      ],
      "title": "synth_city_preflight_requestArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_prepare_operator_action_contexts",
    "description": "Prepare issue records for the current Leader's intended human requests.\n\n    Entries use the backlog assessment schema. Supply only the assigned issues\n    that have intended human_actions. Use required_actor operator. Up to sixteen\n    unique actions and eight PRs are allowed. PRs need their full expected head.\n    Inspection actions require a current stopped attempt.\n\n    Publish the completed templates in the main issue body before requesting\n    input. Preserve other issue facts and other scopes. Clear or supersede old\n    records when the request changes. A PR record must include its target and\n    reviewed head. Do not leave instructions only in Mail or comments.\n    After publication, read fresh backlog coordination and pass its private\n    snapshot_token to the normal assessment tool. This preparation is read-only\n    and grants no approval, lease, retry, merge or milestone authority.\n    ",
    "inputSchema": {
      "properties": {
        "scope_id": {
          "title": "Scope Id",
          "type": "integer"
        },
        "entries": {
          "items": {
            "additionalProperties": true,
            "type": "object"
          },
          "title": "Entries",
          "type": "array"
        }
      },
      "required": [
        "scope_id",
        "entries"
      ],
      "title": "synth_city_prepare_operator_action_contextsArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_prepare_work_remaining_summary",
    "description": "Leader-only: prepare three short public lines for the main GitHub issue and PR.\n\n    This tool does not publish to GitHub. Use existing authorized GitHub access.\n    State what remains and who acts next. An effort range covers active work only;\n    name its scope and confidence. Omit both bounds when the estimate is unknown.\n    Publish after a safe checkpoint and refresh after source, scope or phase changes.\n    Reports grant no approval and do not satisfy review, CI or milestone gates.\n    Do not include private values, raw output, prompts or an inferred percentage.\n    A progress_context_unavailable error can include a reason. The status_changed\n    reason is retryable after the server's one automatic retry.\n    ",
    "inputSchema": {
      "properties": {
        "work_item_id": {
          "title": "Work Item Id",
          "type": "integer"
        },
        "remaining": {
          "title": "Remaining",
          "type": "string"
        },
        "next_action": {
          "title": "Next Action",
          "type": "string"
        },
        "effort_low_minutes": {
          "anyOf": [
            {
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Effort Low Minutes"
        },
        "effort_high_minutes": {
          "anyOf": [
            {
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Effort High Minutes"
        },
        "confidence": {
          "default": "unknown",
          "title": "Confidence",
          "type": "string"
        },
        "effort_scope": {
          "default": "",
          "title": "Effort Scope",
          "type": "string"
        },
        "completed": {
          "default": "",
          "title": "Completed",
          "type": "string"
        },
        "assumptions": {
          "default": "",
          "title": "Assumptions",
          "type": "string"
        }
      },
      "required": [
        "work_item_id",
        "remaining",
        "next_action"
      ],
      "title": "synth_city_prepare_work_remaining_summaryArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_publish_pull_summary",
    "description": "Leader-only: write or refresh the system-owned summary comment of a PR.\n\n    It creates one comment and then edits only that comment by id. It never edits a PR or issue body, an\n    operator record or any other comment, and it grants no approval, review or merge authority.\n    ",
    "inputSchema": {
      "properties": {
        "scope_id": {
          "title": "Scope Id",
          "type": "integer"
        },
        "pull_number": {
          "title": "Pull Number",
          "type": "integer"
        }
      },
      "required": [
        "scope_id",
        "pull_number"
      ],
      "title": "synth_city_publish_pull_summaryArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_read_maintainer_messages",
    "description": "Read unread messages from the maintainer for a team you supervise. The messages grant no authority.",
    "inputSchema": {
      "properties": {
        "team_id": {
          "title": "Team Id",
          "type": "integer"
        }
      },
      "required": [
        "team_id"
      ],
      "title": "synth_city_read_maintainer_messagesArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_record_campaign_design_verdict",
    "description": "Record a verdict for the exact integration build you reviewed.\n\n    Describe how you ran the preview. For each configured viewport use evidence with\n    kind screenshot, viewport width, and a stable HTTPS url. Use kind output and a\n    stable HTTPS url for nonvisual evidence. Findings have element, kind, severity\n    (minor, major, or blocking), and detail. Use a finding for each differs or missing\n    element. Evidence links and descriptions must be safe to share with the campaign.\n    ",
    "inputSchema": {
      "properties": {
        "review_id": {
          "title": "Review Id",
          "type": "integer"
        },
        "head_sha": {
          "title": "Head Sha",
          "type": "string"
        },
        "verdict": {
          "enum": [
            "matches",
            "differs",
            "missing"
          ],
          "title": "Verdict",
          "type": "string"
        },
        "run_notes": {
          "title": "Run Notes",
          "type": "string"
        },
        "evidence": {
          "items": {
            "additionalProperties": true,
            "type": "object"
          },
          "title": "Evidence",
          "type": "array"
        },
        "findings": {
          "anyOf": [
            {
              "items": {
                "additionalProperties": true,
                "type": "object"
              },
              "type": "array"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Findings"
        }
      },
      "required": [
        "review_id",
        "head_sha",
        "verdict",
        "run_notes",
        "evidence"
      ],
      "title": "synth_city_record_campaign_design_verdictArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_record_head_review",
    "description": "Assigned verifier records an explicit ACCEPTED or CHANGES_REQUIRED verdict for the PR's exact current head.\n\n    The verdict is required and is never inferred from the summary. Auto-merge needs an accepted fact for the\n    current head. The fact grants no source or readiness authority.\n    First publish a comment-only review on the pull request at the exact head. Then record the verdict with\n    that review's link as evidence_url: https://github.com/<owner>/<repo>/pull/<number>#pullrequestreview-<id>.\n    For changes required, use a cause from the review binding. An acceptance can\n    link earlier findings via corrections with review_kind, review_id and an\n    optional repository-relative regression_test.\n    The review_kind argument records a general or security verdict for that head.\n    ",
    "inputSchema": {
      "properties": {
        "work_item_id": {
          "title": "Work Item Id",
          "type": "integer"
        },
        "dispatch_nonce": {
          "title": "Dispatch Nonce",
          "type": "string"
        },
        "head_sha": {
          "title": "Head Sha",
          "type": "string"
        },
        "verdict": {
          "title": "Verdict",
          "type": "string"
        },
        "summary": {
          "title": "Summary",
          "type": "string"
        },
        "evidence_url": {
          "title": "Evidence Url",
          "type": "string"
        },
        "cause": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Cause"
        },
        "corrections": {
          "anyOf": [
            {
              "items": {
                "additionalProperties": true,
                "type": "object"
              },
              "type": "array"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Corrections"
        },
        "review_kind": {
          "default": "general",
          "enum": [
            "general",
            "security"
          ],
          "title": "Review Kind",
          "type": "string"
        }
      },
      "required": [
        "work_item_id",
        "dispatch_nonce",
        "head_sha",
        "verdict",
        "summary",
        "evidence_url"
      ],
      "title": "synth_city_record_head_reviewArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_record_revision_review",
    "description": "Assigned independent reviewer records CHANGES REQUIRED (default) or ACCEPTED for this exact submitted head.\n\n    First publish a comment-only review on the pull request at the exact head. Then record the verdict with\n    that review's link as evidence_url: https://github.com/<owner>/<repo>/pull/<number>#pullrequestreview-<id>.\n    This fact grants no source, readiness or merge authority.\n    A separate current-Leader settlement must act on it. For changes required,\n    choose a cause from the review binding. On acceptance, corrections can name\n    earlier findings with review_kind, review_id and an optional regression_test.\n    ",
    "inputSchema": {
      "properties": {
        "work_item_id": {
          "title": "Work Item Id",
          "type": "integer"
        },
        "revision": {
          "title": "Revision",
          "type": "integer"
        },
        "dispatch_nonce": {
          "title": "Dispatch Nonce",
          "type": "string"
        },
        "head_sha": {
          "title": "Head Sha",
          "type": "string"
        },
        "summary": {
          "title": "Summary",
          "type": "string"
        },
        "evidence_url": {
          "title": "Evidence Url",
          "type": "string"
        },
        "verdict": {
          "default": "changes_required",
          "title": "Verdict",
          "type": "string"
        },
        "cause": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Cause"
        },
        "corrections": {
          "anyOf": [
            {
              "items": {
                "additionalProperties": true,
                "type": "object"
              },
              "type": "array"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Corrections"
        }
      },
      "required": [
        "work_item_id",
        "revision",
        "dispatch_nonce",
        "head_sha",
        "summary",
        "evidence_url"
      ],
      "title": "synth_city_record_revision_reviewArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_render_github_summary",
    "description": "Render one short current summary in an issue or PR body.\n\n    Supply goal, status, completed, remaining, next_action and human_action.\n    Status is Working, Checking, Awaiting review, Blocked or Complete.\n    Optional effort bounds are minutes of active work, with confidence and scope.\n    Waiting is a separate description. Source SHA is an optional public checkpoint.\n    Read the current body with existing authorized GitHub access before rendering.\n    The tool preserves all text outside its deck:current-summary block.\n    It refuses ambiguous markers, private summary text and a changed expected body hash.\n    It performs no GitHub write and grants no approval, merge or milestone authority.\n    Use one responsible body publisher. Reconcile concurrent edits before publication.\n    ",
    "inputSchema": {
      "properties": {
        "current_body": {
          "title": "Current Body",
          "type": "string"
        },
        "summary": {
          "additionalProperties": true,
          "title": "Summary",
          "type": "object"
        },
        "expected_body_sha256": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Expected Body Sha256"
        }
      },
      "required": [
        "current_body",
        "summary"
      ],
      "title": "synth_city_render_github_summaryArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_render_pull_summary",
    "description": "Leader-only, read-only: render the generated Human review summary and Work remaining blocks of a PR.\n\n    Facts come from recorded work, review and check facts, or from GitHub alone for a pull request that is not a\n    dispatched work item (plan, review and effort then read 'not recorded'). Estimate is always Unknown here;\n    the recorded effort limit is shown on its own line and is not an estimate of remaining work.\n    If the tool returns github_checks_unavailable (HTTP 503), retry after a short delay.\n    This call writes nothing and grants no approval, review or merge authority.\n    ",
    "inputSchema": {
      "properties": {
        "scope_id": {
          "title": "Scope Id",
          "type": "integer"
        },
        "pull_number": {
          "title": "Pull Number",
          "type": "integer"
        }
      },
      "required": [
        "scope_id",
        "pull_number"
      ],
      "title": "synth_city_render_pull_summaryArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_reply",
    "description": "Reply in an existing thread. If the root is a pending context request addressed\n    to you, your reply is recorded as the answer and resolves it.",
    "inputSchema": {
      "properties": {
        "thread_root_id": {
          "title": "Thread Root Id",
          "type": "integer"
        },
        "body": {
          "title": "Body",
          "type": "string"
        }
      },
      "required": [
        "thread_root_id",
        "body"
      ],
      "title": "synth_city_replyArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_reply_to_owner",
    "description": "Send a message to your owner's chat. Only a managed Supervisor can call this, from its own terminal.\n\n    progress and final answer a message of the owner: give its reference. final also marks it as answered.\n    unprompted starts a message yourself, without a reference. It goes to the chat your owner chose, at most 6 in\n    an hour and 30 in a day. confirmation_request asks the owner to confirm one action on one target; only this\n    kind has action and target. After it, send nothing else until the owner writes: any other message, also a final,\n    cancels the request.\n    idempotency_key is 8 to 64 characters of A-Z a-z 0-9 _ -. Make a new key for each new message. If the outcome is\n    unknown, repeat the call with the same key and the same arguments: it never sends twice. The same call later\n    reads the state again: queued, sent or failed.\n    files are absolute paths of up to 5 files, not links, 10 MB each and 20 MB together: images (.png .jpg .jpeg .gif\n    .webp), .pdf, and text in UTF-8 (.txt .md .csv .json .log). A PDF or text from a hidden folder, or with the name\n    of a credential file, is refused. So copy a file that you received into your checkout first. Look through a log\n    before you send it. The files arrive after the body, which is still required. Not with confirmation_request.\n    Such a call can take 90 seconds. If it ends without an answer, repeat it with the same key, body and files. The\n    files must not change until then, so copy a log that still grows and send the copy.\n    The body is plain text of at most 20,000 characters and 20 parts. Very long code fence marks can need more\n    parts, and are refused.\n    ",
    "inputSchema": {
      "properties": {
        "body": {
          "title": "Body",
          "type": "string"
        },
        "kind": {
          "enum": [
            "progress",
            "final",
            "confirmation_request",
            "unprompted"
          ],
          "title": "Kind",
          "type": "string"
        },
        "idempotency_key": {
          "title": "Idempotency Key",
          "type": "string"
        },
        "reference": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Reference"
        },
        "action": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Action"
        },
        "target": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Target"
        },
        "files": {
          "anyOf": [
            {
              "items": {
                "type": "string"
              },
              "type": "array"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Files"
        }
      },
      "required": [
        "body",
        "kind",
        "idempotency_key"
      ],
      "title": "synth_city_reply_to_ownerArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_report_backlog_assessment",
    "description": "Current Leader: submit one advisory disposition per assigned issue.\n\n    Each entry: issue_number; disposition (eligible, dependency_blocked,\n    human_decision_blocked, resource_blocked, completed, needs_scope_clarification,\n    standing); reason (admission, dependency, m1a_acceptance, pilot_decision,\n    m1b_acceptance, authority_prerequisite, human_merge, review_evidence, resource,\n    owner, scope_clarification, complete, standing, unknown); required_actor\n    (leader, operator, owner, reviewer, none); evidence_issue_numbers (assigned\n    positive issue numbers, at least one). Unknown/out-of-scope evidence is refused.\n\n    An entry may also include human_actions (at most four per entry,16 overall):\n    kind (review_pr, merge_pr, pilot_decision, milestone_acceptance, provide_evidence,\n    scope_clarification, inspect_attempt, inspect_checkpoint); readiness (requested, waiting_for_prerequisites);\n    prerequisite_issue_numbers (assigned references). PR actions require\n    pull_request_number and expected_head_sha (full40-character lowercase SHA;\n    at most eight distinct PRs). Fresh same-repository/open/head checks are required.\n    Include standing documentation PRs as explicit human requests in their assigned\n    standing issue. Distinguish current review requests from future pilot/acceptance\n    gates; never mark a gated decision requested before its prerequisites permit it.\n    These requests appear above the Roster and Autonomy tabs and grant no authority.\n    Human actions require required_actor operator. Before reporting requested,\n    prepare and publish current issue instructions with\n    synth_city_prepare_operator_action_contexts. Missing, stale or changed records are\n    refused. Clear or supersede replaced records in the issue body first.\n    Automatic dispatch requests use synth_city_get_operator_action_contexts templates.\n\n    Pass snapshot_token from a fresh synth_city_get_backlog_coordination read to publish\n    while already working, even when notification quota is exhausted or no request\n    has been sent (request_sequence may be zero). This spends no notification quota.\n    A changed or expired read requires a fresh read; never reuse it for a correction.\n    Omitting the token retains the legacy one-assessment-per-notification protocol.\n\n    Assessments do not approve implementation, add dispatch labels, release leases,\n    change policy or satisfy human merge/milestone gates. Stale requests, OFF/HOLD\n    and a changed Leader binding are refused. Use the existing authorized admission\n    workflow only after verifying every reviewed gate and resource assignment.\n    ",
    "inputSchema": {
      "properties": {
        "scope_id": {
          "title": "Scope Id",
          "type": "integer"
        },
        "generation": {
          "title": "Generation",
          "type": "integer"
        },
        "request_sequence": {
          "title": "Request Sequence",
          "type": "integer"
        },
        "entries": {
          "items": {
            "additionalProperties": true,
            "type": "object"
          },
          "title": "Entries",
          "type": "array"
        },
        "snapshot_token": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Snapshot Token"
        }
      },
      "required": [
        "scope_id",
        "generation",
        "request_sequence",
        "entries"
      ],
      "title": "synth_city_report_backlog_assessmentArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_report_dispatch_status",
    "description": "Report progress on a GitHub issue dispatched by Albiex Synth City.\n\n    status is one of: triaging, ack_received, in_progress, pr_ready (with\n    head_ref), pr_opened (with pr_number), handoff_initiated (with\n    reassign_to_slot_id), handoff_accepted, handoff_withdrawn, blocked, continuation_completed,\n    diagnostic_completed, workspace_released. Both completion statuses require\n    revision, dispatch_nonce, current_head_sha, summary, evidence, and lease_token.\n    diagnostic_completed is accepted only after the PR tree is restored exactly to\n    the approved diagnostic baseline. Never send both head_ref and pr_number. Report\n    ack_received only after the designated\n    leader records an explicit approved decision with synth_city_approve_work_item;\n    prose replies are not approval. The current Leader uses handoff_withdrawn\n    with the work item id to withdraw a queued handoff. Other reports use the\n    authorized owner or target and the lease token when required.\n    ",
    "inputSchema": {
      "properties": {
        "work_item_id": {
          "title": "Work Item Id",
          "type": "integer"
        },
        "status": {
          "title": "Status",
          "type": "string"
        },
        "pr_number": {
          "anyOf": [
            {
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Pr Number"
        },
        "head_ref": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Head Ref"
        },
        "reassign_to_slot_id": {
          "anyOf": [
            {
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Reassign To Slot Id"
        },
        "note": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Note"
        },
        "lease_token": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Lease Token"
        },
        "revision": {
          "anyOf": [
            {
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Revision"
        },
        "dispatch_nonce": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Dispatch Nonce"
        },
        "current_head_sha": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Current Head Sha"
        },
        "summary": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Summary"
        },
        "evidence": {
          "anyOf": [
            {
              "additionalProperties": true,
              "type": "object"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Evidence"
        }
      },
      "required": [
        "work_item_id",
        "status"
      ],
      "title": "synth_city_report_dispatch_statusArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_report_owner_followup",
    "description": "Current Leader: persist or resolve a bounded owner settlement watch.\n\n    Read synth_city_get_backlog_coordination immediately before this call. Select the\n    current owner_followups entry. Keep its followup_token private and use its\n    event_sequence as expected_sequence. Use action watch and reason\n    unfinished_authorized_work before ending a turn with unfinished initial\n    implementation. Watch supports current revision0 work with a tracked PR.\n    Arrange the next authorized action before ending your turn.\n\n    For an observed pending event, use action assess and reason\n    next_action_arranged, blocked, or complete. This records only a coordination\n    disposition. A Mail read or an older backlog assessment does not resolve it.\n    If work remains, read again and register the next watch. Changed authority,\n    event, binding, policy, expired challenges and OFF/HOLD refuse stale writes.\n    A watch never wakes the owner, renews a lease, resets budgets, approves work,\n    merges a PR, or satisfies a review or milestone gate.\n    ",
    "inputSchema": {
      "properties": {
        "scope_id": {
          "title": "Scope Id",
          "type": "integer"
        },
        "work_item_id": {
          "title": "Work Item Id",
          "type": "integer"
        },
        "action": {
          "title": "Action",
          "type": "string"
        },
        "reason": {
          "title": "Reason",
          "type": "string"
        },
        "expected_sequence": {
          "title": "Expected Sequence",
          "type": "integer"
        },
        "followup_token": {
          "title": "Followup Token",
          "type": "string"
        }
      },
      "required": [
        "scope_id",
        "work_item_id",
        "action",
        "reason",
        "expected_sequence",
        "followup_token"
      ],
      "title": "synth_city_report_owner_followupArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_request_context",
    "description": "Ask another Agent Mail participant a non-authoritative structured question.\n\n    Creates a pending context request they will be nudged to answer. For initial-plan\n    approval, use synth_city_request_work_item_approval instead; a context answer cannot\n    authorize implementation.\n    ",
    "inputSchema": {
      "properties": {
        "to_member_id": {
          "title": "To Member Id",
          "type": "integer"
        },
        "topic": {
          "title": "Topic",
          "type": "string"
        },
        "why_needed": {
          "default": "",
          "title": "Why Needed",
          "type": "string"
        },
        "files_or_symbols": {
          "anyOf": [
            {
              "items": {
                "type": "string"
              },
              "type": "array"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Files Or Symbols"
        },
        "work_item_id": {
          "anyOf": [
            {
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Work Item Id"
        },
        "dispatch_nonce": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Dispatch Nonce"
        }
      },
      "required": [
        "to_member_id",
        "topic"
      ],
      "title": "synth_city_request_contextArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_request_continuation",
    "description": "Request one bounded continuation revision from the designated Leader.",
    "inputSchema": {
      "properties": {
        "work_item_id": {
          "title": "Work Item Id",
          "type": "integer"
        },
        "dispatch_nonce": {
          "title": "Dispatch Nonce",
          "type": "string"
        },
        "phase": {
          "title": "Phase",
          "type": "string"
        },
        "execution_target": {
          "title": "Execution Target",
          "type": "string"
        },
        "summary": {
          "title": "Summary",
          "type": "string"
        },
        "allowed_paths": {
          "items": {
            "type": "string"
          },
          "title": "Allowed Paths",
          "type": "array"
        },
        "allowed_actions": {
          "items": {
            "type": "string"
          },
          "title": "Allowed Actions",
          "type": "array"
        },
        "allowed_commands": {
          "items": {
            "type": "string"
          },
          "title": "Allowed Commands",
          "type": "array"
        },
        "prohibited_actions": {
          "items": {
            "type": "string"
          },
          "title": "Prohibited Actions",
          "type": "array"
        },
        "max_failed_heads": {
          "title": "Max Failed Heads",
          "type": "integer"
        },
        "tool_fallbacks": {
          "additionalProperties": true,
          "title": "Tool Fallbacks",
          "type": "object"
        },
        "lease_token": {
          "title": "Lease Token",
          "type": "string"
        }
      },
      "required": [
        "work_item_id",
        "dispatch_nonce",
        "phase",
        "execution_target",
        "summary",
        "allowed_paths",
        "allowed_actions",
        "allowed_commands",
        "prohibited_actions",
        "max_failed_heads",
        "tool_fallbacks",
        "lease_token"
      ],
      "title": "synth_city_request_continuationArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_request_scope_amendment",
    "description": "Request a bounded healthy scope amendment. Fresh Leader decision and owner activation are required.\n\n    allowed_paths is the whole effective set: name every approved path you keep, not only the new ones. List each\n    approved path you deliberately drop in withdrawn_paths; otherwise the request is refused with\n    amendment_base_paths_omitted (a wrong withdrawal is amendment_withdrawn_paths_invalid).\n    ",
    "inputSchema": {
      "properties": {
        "work_item_id": {
          "title": "Work Item Id",
          "type": "integer"
        },
        "dispatch_nonce": {
          "title": "Dispatch Nonce",
          "type": "string"
        },
        "execution_target": {
          "title": "Execution Target",
          "type": "string"
        },
        "summary": {
          "title": "Summary",
          "type": "string"
        },
        "allowed_paths": {
          "items": {
            "type": "string"
          },
          "title": "Allowed Paths",
          "type": "array"
        },
        "allowed_actions": {
          "items": {
            "type": "string"
          },
          "title": "Allowed Actions",
          "type": "array"
        },
        "allowed_commands": {
          "items": {
            "type": "string"
          },
          "title": "Allowed Commands",
          "type": "array"
        },
        "prohibited_actions": {
          "items": {
            "type": "string"
          },
          "title": "Prohibited Actions",
          "type": "array"
        },
        "max_failed_heads": {
          "title": "Max Failed Heads",
          "type": "integer"
        },
        "tool_fallbacks": {
          "additionalProperties": true,
          "title": "Tool Fallbacks",
          "type": "object"
        },
        "lease_token": {
          "title": "Lease Token",
          "type": "string"
        },
        "withdrawn_paths": {
          "anyOf": [
            {
              "items": {
                "type": "string"
              },
              "type": "array"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Withdrawn Paths"
        }
      },
      "required": [
        "work_item_id",
        "dispatch_nonce",
        "execution_target",
        "summary",
        "allowed_paths",
        "allowed_actions",
        "allowed_commands",
        "prohibited_actions",
        "max_failed_heads",
        "tool_fallbacks",
        "lease_token"
      ],
      "title": "synth_city_request_scope_amendmentArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_request_work_item_approval",
    "description": "Submit the current work item's initial plan to its designated Leader.\n\n    This creates normalized approval authority and returns its stable request id.\n    Do not use synth_city_request_context for initial-plan approval; ordinary context\n    questions are non-authoritative.\n    ",
    "inputSchema": {
      "properties": {
        "work_item_id": {
          "title": "Work Item Id",
          "type": "integer"
        },
        "dispatch_nonce": {
          "title": "Dispatch Nonce",
          "type": "string"
        },
        "summary": {
          "title": "Summary",
          "type": "string"
        },
        "plan_metadata": {
          "anyOf": [
            {
              "additionalProperties": true,
              "type": "object"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Plan Metadata"
        }
      },
      "required": [
        "work_item_id",
        "dispatch_nonce",
        "summary"
      ],
      "title": "synth_city_request_work_item_approvalArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_retry_work_item",
    "description": "Leader-only: request a new attempt of a stopped item after its cause is fixed.\n\n    Not for dependencies, unless the item's reason says that it can be retried.\n    Pass the work_item_id and a short reason. Rejected (409) if the item is not\n    escalated.\n    ",
    "inputSchema": {
      "properties": {
        "work_item_id": {
          "title": "Work Item Id",
          "type": "integer"
        },
        "reason": {
          "default": "",
          "title": "Reason",
          "type": "string"
        }
      },
      "required": [
        "work_item_id"
      ],
      "title": "synth_city_retry_work_itemArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_send_maintainer_message",
    "description": "Send to the factory maintainer for a team you supervise. Returns the message ID and maintainer last seen.\n    Urgent messages still unread after 30 minutes appear in the Directors' app. Reuse the key for the same send.",
    "inputSchema": {
      "properties": {
        "team_id": {
          "title": "Team Id",
          "type": "integer"
        },
        "text": {
          "title": "Text",
          "type": "string"
        },
        "idempotency_key": {
          "title": "Idempotency Key",
          "type": "string"
        },
        "urgent": {
          "default": false,
          "title": "Urgent",
          "type": "boolean"
        }
      },
      "required": [
        "team_id",
        "text",
        "idempotency_key"
      ],
      "title": "synth_city_send_maintainer_messageArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_send_message",
    "description": "Send a plain message to a team member or the current bound Supervisor.\n    Set exactly one target. For context requests use synth_city_request_context.\n    For handoffs use synth_city_create_handoff. Supervisor messages grant no authority.",
    "inputSchema": {
      "properties": {
        "to_member_id": {
          "anyOf": [
            {
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "To Member Id"
        },
        "body": {
          "default": "",
          "title": "Body",
          "type": "string"
        },
        "subject": {
          "default": "",
          "title": "Subject",
          "type": "string"
        },
        "to_supervisor_actor_id": {
          "anyOf": [
            {
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "To Supervisor Actor Id"
        }
      },
      "title": "synth_city_send_messageArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_set_issue_difficulty",
    "description": "Set the GitHub issue difficulty during triage as the current Leader.\n\n    A Director, bound Supervisor, or direct GitHub selection is protected.\n    Successful writes return the difficulty and its Factory actor provenance.\n    ",
    "inputSchema": {
      "properties": {
        "work_item_id": {
          "title": "Work Item Id",
          "type": "integer"
        },
        "difficulty": {
          "enum": [
            "low",
            "medium",
            "high"
          ],
          "title": "Difficulty",
          "type": "string"
        }
      },
      "required": [
        "work_item_id",
        "difficulty"
      ],
      "title": "synth_city_set_issue_difficultyArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_settle_accepted_revision",
    "description": "Current Leader completes a submitted revision from a current independent ACCEPTED review.\n\n    Every required job must be successful at the exact head with GitHub Actions provenance.\n    This does not mark the PR ready, merge, lift a pause or HOLD, waive a prohibition,\n    change policy or budgets, release a lease or approve source.\n    ",
    "inputSchema": {
      "properties": {
        "work_item_id": {
          "title": "Work Item Id",
          "type": "integer"
        },
        "review_id": {
          "title": "Review Id",
          "type": "integer"
        },
        "dispatch_nonce": {
          "title": "Dispatch Nonce",
          "type": "string"
        },
        "reason": {
          "title": "Reason",
          "type": "string"
        }
      },
      "required": [
        "work_item_id",
        "review_id",
        "dispatch_nonce",
        "reason"
      ],
      "title": "synth_city_settle_accepted_revisionArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_submit_campaign_summary",
    "description": "Submit checked findings to a campaign pace request addressed to you.\n\n    Send 1\u201312 findings with a title, Markdown reading, 1\u20136 figures and optional section anchor links.\n    A figure has a catalog path, value and unit. Use catalog units for exact values, or convert seconds\n    to minutes/hours and fractions to percent. Converted values may differ by at most half a unit of\n    the last written decimal digit, inclusive. Use a decimal string to preserve trailing zeros.\n    Unknown and mismatched figures are refused together. Replaying the same content is safe.\n    ",
    "inputSchema": {
      "properties": {
        "request_id": {
          "title": "Request Id",
          "type": "integer"
        },
        "snapshot_version": {
          "title": "Snapshot Version",
          "type": "integer"
        },
        "findings": {
          "items": {
            "additionalProperties": true,
            "type": "object"
          },
          "title": "Findings",
          "type": "array"
        }
      },
      "required": [
        "request_id",
        "snapshot_version",
        "findings"
      ],
      "title": "synth_city_submit_campaign_summaryArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_supervisor_checkin",
    "description": "Promise the next supervisor check with an ISO 8601 UTC time.\n    Only the bound external actor can call this tool. The promise grants no authority.\n    The controller derives health. The next check must be within 24 hours.",
    "inputSchema": {
      "properties": {
        "preset_id": {
          "title": "Preset Id",
          "type": "integer"
        },
        "next_check_at": {
          "title": "Next Check At",
          "type": "string"
        },
        "note": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Note"
        }
      },
      "required": [
        "preset_id",
        "next_check_at"
      ],
      "title": "synth_city_supervisor_checkinArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_update_team_campaign",
    "description": "Campaign metadata must be updated from the UI.\n\n    This tool sends the request as Agent Mail for an audited refusal. The legacy\n    Director key argument is ignored.\n    ",
    "inputSchema": {
      "properties": {
        "preset_id": {
          "title": "Preset Id",
          "type": "integer"
        },
        "backlog_milestone": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Backlog Milestone"
        },
        "planned_decisions": {
          "anyOf": [
            {
              "items": {
                "additionalProperties": true,
                "type": "object"
              },
              "type": "array"
            },
            {
              "type": "null"
            }
          ],
          "title": "Planned Decisions"
        },
        "director_key": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Director Key"
        }
      },
      "required": [
        "preset_id",
        "backlog_milestone",
        "planned_decisions"
      ],
      "title": "synth_city_update_team_campaignArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_update_team_parent_issue",
    "description": "Set a team's GitHub parent issue link. Use null to clear the link.\n\n    This operation changes only the parent link. It grants no execution authority.\n    ",
    "inputSchema": {
      "properties": {
        "preset_id": {
          "title": "Preset Id",
          "type": "integer"
        },
        "parent_issue_url": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Parent Issue Url"
        }
      },
      "required": [
        "preset_id",
        "parent_issue_url"
      ],
      "title": "synth_city_update_team_parent_issueArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_watch_required_checks",
    "description": "Register or clear the current head's independent reviewer for scheduled CI notices.\n\n    Only the current designated Leader may bind a current enabled team reviewer.\n    Use a full PR head SHA and current attempt revision. Repeat for each new head.\n    Pass null to clear the reviewer. Completion wakes are durable and deduplicated.\n    A watch grants no approval, acceptance, retry, lease or merge authority.\n    ",
    "inputSchema": {
      "properties": {
        "work_item_id": {
          "title": "Work Item Id",
          "type": "integer"
        },
        "dispatch_nonce": {
          "title": "Dispatch Nonce",
          "type": "string"
        },
        "scope_revision": {
          "title": "Scope Revision",
          "type": "integer"
        },
        "head_sha": {
          "title": "Head Sha",
          "type": "string"
        },
        "reviewer_member_id": {
          "anyOf": [
            {
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "title": "Reviewer Member Id"
        }
      },
      "required": [
        "work_item_id",
        "dispatch_nonce",
        "scope_revision",
        "head_sha",
        "reviewer_member_id"
      ],
      "title": "synth_city_watch_required_checksArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_whoami",
    "description": "Register with Albiex Synth City Agent Mail and return your participant identity, role,\n    charter, repo, live status, and unread/pending inbox counts. Call this once when\n    starting coordinated work.",
    "inputSchema": {
      "properties": {},
      "title": "synth_city_whoamiArguments",
      "type": "object"
    }
  },
  {
    "name": "synth_city_withdraw_revision_review",
    "description": "Withdraw your active negative review disposition. History is retained.",
    "inputSchema": {
      "properties": {
        "work_item_id": {
          "title": "Work Item Id",
          "type": "integer"
        },
        "review_id": {
          "title": "Review Id",
          "type": "integer"
        },
        "dispatch_nonce": {
          "title": "Dispatch Nonce",
          "type": "string"
        }
      },
      "required": [
        "work_item_id",
        "review_id",
        "dispatch_nonce"
      ],
      "title": "synth_city_withdraw_revision_reviewArguments",
      "type": "object"
    }
  }
] as const

export const privateTools = [
  {
    "name": "__synth_city_mail_close_generation",
    "description": "Private lifecycle control; not a model tool.",
    "inputSchema": {
      "properties": {},
      "title": "__synth_city_mail_close_generationArguments",
      "type": "object",
      "additionalProperties": false
    }
  }
] as const
