import os
from pathlib import Path
import base64
import json
import operator
import re
import uuid
from typing import Annotated, Any, Dict, Iterator, List, Optional, Sequence, Tuple, TypedDict, Union

import requests
from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import close_old_connections, connection
from django.utils import timezone

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    BaseCheckpointSaver,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
)
from langgraph.graph import END, START, StateGraph
import sentry_sdk

from tools.models import (
    CustomTool,
    FailedWebhookJob,
    LangGraphCheckpointModel,
    LangGraphCheckpointWriteModel,
    UserOAuthToken,
    WebhookEventJob,
)
from tools.services.notification_service import NotificationService
from tools.services.email_service import EmailService
from tools.services.oauth_service import OAuthService
from tools.services.general_tools import (
    DocumentExtractorTool,
    ImageExtractorTool,
    ImageOcrTool,
    ImagesToPdfTool,
    EmailSenderTool,
    ApiCallerTool,
    PayloadExtractorTool,
    ToolCatalogManager,
    GeneralToolsError,
)
from core.logger import (
    app_logger,
    graph_log,
    set_sentry_trace_context,
    node_tool_selector_log,
    node_context_creator_log,
    node_tool_planner_log,
    node_hitl_gatekeeper_log,
    node_tool_executor_log,
)
from tools.services.llm_router import LLMRouter
from tools.services.image_service import FileUploadService, ImageUploadService
from tools.schemas import CONTEXT_CREATOR_FORMAT_STR


# ---------------------------------------------------------------------------
# 1. Custom Django ORM Checkpointer for LangGraph
# ---------------------------------------------------------------------------
class DjangoORMCheckpointer(BaseCheckpointSaver):
    """
    Production-grade database-backed checkpointer for LangGraph using Django ORM.
    Persists checkpoints and intermediate task writes across graph interruptions (HITL).
    Encodes binary msgpack/serde bytes to Base64 dictionaries to ensure safe storage in Django JSONFields.
    """

    @staticmethod
    def _encode_typed(typed_data: Any) -> Optional[Dict[str, str]]:
        """
        Encodes a (type, bytes) tuple from serde.dumps_typed into a JSON-safe dictionary
        with base64-encoded bytes so it can be stored inside Django's JSONField.
        """
        if typed_data is None:
            return None
        if isinstance(typed_data, (tuple, list)) and len(typed_data) == 2:
            type_str, data_bytes = typed_data
            if isinstance(data_bytes, bytes):
                return {
                    "type": str(type_str),
                    "data": base64.b64encode(data_bytes).decode("ascii"),
                }
            elif isinstance(data_bytes, str):
                return {
                    "type": str(type_str),
                    "data": base64.b64encode(data_bytes.encode("utf-8")).decode("ascii"),
                }
        if isinstance(typed_data, dict):
            return typed_data
        return {"type": "raw", "data": str(typed_data)}

    @staticmethod
    def _decode_typed(data: Any) -> Optional[Tuple[str, bytes]]:
        """
        Decodes a JSON-safe dictionary with base64 data back into the (type, bytes)
        tuple expected by serde.loads_typed.
        """
        if data is None:
            return None
        if isinstance(data, dict) and "type" in data and "data" in data:
            data_str = data["data"]
            try:
                decoded_bytes = base64.b64decode(str(data_str).encode("ascii"))
            except Exception:
                decoded_bytes = str(data_str).encode("utf-8")
            return (str(data["type"]), decoded_bytes)
        if isinstance(data, (tuple, list)) and len(data) == 2:
            type_str, data_bytes = data
            if isinstance(data_bytes, str):
                data_bytes = data_bytes.encode("utf-8")
            return (str(type_str), data_bytes)
        return ("raw", str(data).encode("utf-8"))

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        thread_id = str(config["configurable"]["thread_id"])
        checkpoint_ns = str(config["configurable"].get("checkpoint_ns", ""))
        checkpoint_id = checkpoint["id"]
        parent_checkpoint_id = config["configurable"].get("checkpoint_id")

        serialized_checkpoint = self._encode_typed(self.serde.dumps_typed(checkpoint))
        serialized_metadata = self._encode_typed(self.serde.dumps_typed(metadata))

        LangGraphCheckpointModel.objects.update_or_create(
            thread_id=thread_id,
            checkpoint_ns=checkpoint_ns,
            checkpoint_id=checkpoint_id,
            defaults={
                "parent_checkpoint_id": parent_checkpoint_id,
                "checkpoint": serialized_checkpoint,
                "metadata": serialized_metadata,
            },
        )

        return {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": checkpoint_ns,
                "checkpoint_id": checkpoint_id,
            }
        }

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[Tuple[str, Any]],
        task_id: str,
    ) -> None:
        thread_id = str(config["configurable"]["thread_id"])
        checkpoint_ns = str(config["configurable"].get("checkpoint_ns", ""))
        checkpoint_id = str(config["configurable"]["checkpoint_id"])

        write_objs = []
        for idx, (channel, val) in enumerate(writes):
            encoded_val = self._encode_typed(self.serde.dumps_typed(val))
            write_objs.append(
                LangGraphCheckpointWriteModel(
                    thread_id=thread_id,
                    checkpoint_ns=checkpoint_ns,
                    checkpoint_id=checkpoint_id,
                    task_id=task_id,
                    idx=idx,
                    channel=channel,
                    type=encoded_val["type"] if encoded_val else None,
                    value=encoded_val,
                )
            )

        if write_objs:
            LangGraphCheckpointWriteModel.objects.bulk_create(
                write_objs,
                update_conflicts=True,
                update_fields=["channel", "type", "value"],
                unique_fields=["thread_id", "checkpoint_ns", "checkpoint_id", "task_id", "idx"]
            )

    def get_tuple(self, config: RunnableConfig) -> Optional[CheckpointTuple]:
        thread_id = str(config["configurable"]["thread_id"])
        checkpoint_ns = str(config["configurable"].get("checkpoint_ns", ""))
        checkpoint_id = config["configurable"].get("checkpoint_id")

        query = LangGraphCheckpointModel.objects.filter(
            thread_id=thread_id,
            checkpoint_ns=checkpoint_ns,
        )
        if checkpoint_id:
            record = query.filter(checkpoint_id=checkpoint_id).first()
        else:
            record = query.order_by("-created_at").first()

        if not record:
            return None

        checkpoint = self.serde.loads_typed(self._decode_typed(record.checkpoint))
        metadata = self.serde.loads_typed(self._decode_typed(record.metadata))

        writes_records = LangGraphCheckpointWriteModel.objects.filter(
            thread_id=thread_id,
            checkpoint_ns=checkpoint_ns,
            checkpoint_id=record.checkpoint_id,
        ).order_by("idx")

        pending_writes = [
            (w.task_id, w.channel, self.serde.loads_typed(self._decode_typed(w.value)))
            for w in writes_records
        ]

        parent_config = None
        if record.parent_checkpoint_id:
            parent_config = {
                "configurable": {
                    "thread_id": thread_id,
                    "checkpoint_ns": checkpoint_ns,
                    "checkpoint_id": record.parent_checkpoint_id,
                }
            }

        return CheckpointTuple(
            config={
                "configurable": {
                    "thread_id": thread_id,
                    "checkpoint_ns": checkpoint_ns,
                    "checkpoint_id": record.checkpoint_id,
                }
            },
            checkpoint=checkpoint,
            metadata=metadata,
            parent_config=parent_config,
            pending_writes=pending_writes,
        )

    def list(
        self,
        config: Optional[RunnableConfig],
        *,
        filter: Optional[Dict[str, Any]] = None,
        before: Optional[RunnableConfig] = None,
        limit: Optional[int] = None,
    ) -> Iterator[CheckpointTuple]:
        qs = LangGraphCheckpointModel.objects.all().order_by("-created_at")
        if config and "configurable" in config:
            thread_id = config["configurable"].get("thread_id")
            if thread_id:
                qs = qs.filter(thread_id=thread_id)
            checkpoint_ns = config["configurable"].get("checkpoint_ns")
            if checkpoint_ns is not None:
                qs = qs.filter(checkpoint_ns=checkpoint_ns)
        if limit:
            qs = qs[:limit]

        for record in qs:
            checkpoint = self.serde.loads_typed(self._decode_typed(record.checkpoint))
            metadata = self.serde.loads_typed(self._decode_typed(record.metadata))
            yield CheckpointTuple(
                config={
                    "configurable": {
                        "thread_id": record.thread_id,
                        "checkpoint_ns": record.checkpoint_ns,
                        "checkpoint_id": record.checkpoint_id,
                    }
                },
                checkpoint=checkpoint,
                metadata=metadata,
                parent_config=None,
            )

    # Async compatibility bindings
    async def aget_tuple(self, config: RunnableConfig) -> Optional[CheckpointTuple]:
        return await sync_to_async(self.get_tuple)(config)

    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        return await sync_to_async(self.put)(config, checkpoint, metadata, new_versions)

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[Tuple[str, Any]],
        task_id: str,
    ) -> None:
        return await sync_to_async(self.put_writes)(config, writes, task_id)

    async def alist(
        self,
        config: Optional[RunnableConfig],
        *,
        filter: Optional[Dict[str, Any]] = None,
        before: Optional[RunnableConfig] = None,
        limit: Optional[int] = None,
    ):
        tuples = await sync_to_async(list)(self.list(config, filter=filter, before=before, limit=limit))
        for t in tuples:
            yield t


# ---------------------------------------------------------------------------
# 2. Standardized Data Descriptions & LangGraph State Definition
# ---------------------------------------------------------------------------
DATA_DESCRIPTIONS: Dict[str, str] = {
    "deploy_tool_data": "Configuration and form schema inputs provided by the user when deploying this AI Tool instance (e.g., target API URLs, personal fallback email, recipient preferences, custom parameters).",
    "webhook_data": "Raw runtime data payload received from the inbound webhook or manual trigger (e.g., incoming order data, customer list, event payload, document references).",
    "deployer_data": "Profile and contact details of the user who deployed this AI tool instance (user_id, name, email, phone). Used for on-app alerts, fallback recipient contact, and deployment ownership.",
    "tool_owner_data": "Profile and contact details of the creator/author who built this AI tool template (user_id, name, email, phone). Used for creator notifications and escalation.",
}


class AgentState(TypedDict):
    messages: Annotated[List[Dict[str, str]], operator.add]
    tool_id: int
    tool_slug: str
    user_id: str
    deployment_id: Optional[int]
    thread_id: Optional[str]

    # Standardized 4 data fields with exact user names & descriptions
    deploy_tool_data: Dict[str, Any]
    webhook_data: Any
    deployer_data: Dict[str, Any]
    tool_owner_data: Dict[str, Any]
    data_descriptions: Dict[str, str]

    # Backward-compatibility aliases
    user_details: Dict[str, Any]
    user_tool_data: Dict[str, Any]
    input_data: Dict[str, Any]

    requires_hitl: bool
    approval_status: str  # "pending", "approved", "rejected", "completed"
    execution_result: Optional[Dict[str, Any]]
    auth_token: Optional[str]
    prepared_request: Optional[Dict[str, Any]]
    selected_tools: List[str]  # Ordered tool names from Node 1 (e.g. ["send_email", "api_call"])
    execution_plans: List[Dict[str, Any]]  # Structured array of execution plans matching tool schemas in exact order
    planned_action: Optional[Dict[str, Any]]  # Compatibility alias
    failed_items: List[Dict[str, Any]]  # Items failing validation/execution
    error: Optional[str]

    # Google Products Integration & Asset Quarantine fields
    add_gmail_oauth_flag: Optional[bool]
    google_products: List[str]
    drive_file_mode: Optional[str]
    google_auth_mode: Optional[str]
    email_sender_ids: Optional[Dict[str, Any]]
    quarantined_assets_verified: bool
    google_capability_context: Optional[Dict[str, Any]]
    is_app_execution: Optional[bool]

    # Document Input & Processing Pipeline fields
    documents: Optional[Union[Dict[str, Any], List[Dict[str, Any]]]]
    extracted_context: Optional[str]
    email_attachments: Optional[List[str]]


# ---------------------------------------------------------------------------
# 3. LangGraph Graph Nodes
# ---------------------------------------------------------------------------
def _node_ctx(state: AgentState) -> Dict[str, Any]:
    """Extract canonical Sentry filter fields from AgentState for every graph node."""
    deploy_data = state.get("deploy_tool_data") or state.get("user_tool_data") or {}
    deployer = state.get("deployer_data") or state.get("user_details") or {}
    return {
        "user_id": state.get("user_id") or deployer.get("user_id") or "",
        "tool_id": state.get("tool_id"),
        "deployment_id": state.get("deployment_id") or deploy_data.get("deployment_id"),
        "thread_id": state.get("thread_id") or "",
    }


def tool_selector_node(state: AgentState) -> Dict[str, Any]:
    """
    Node 1 (Tool Selector):
    Evaluates the user's AI-Tool description against our available General Tools registry.
    Uses High Reasoning LLM to select which General Tools must be used and returns an
    ORDERED ARRAY of tool names in the exact sequence they should be executed (e.g. ["send_email", "api_call"]).
    Note: Document extraction is not performed here; it will be handled in the Context Creator Node.
    """
    tool_id = state["tool_id"]
    input_data = state.get("input_data", {})
    user_id = state.get("user_id", "")

    try:
        tool = CustomTool.objects.get(pk=tool_id)
    except CustomTool.DoesNotExist:
        return {
            "error": f"Tool with id {tool_id} does not exist.",
            "messages": [{"role": "assistant", "content": f"Error: Tool {tool_id} not found."}],
        }

    # 1. Resolve Standardized Entities
    deployer_data = state.get("deployer_data") or state.get("user_details") or {}
    tool_owner_data = state.get("tool_owner_data") or {}
    deploy_tool_data = state.get("deploy_tool_data") or state.get("user_tool_data") or {}
    webhook_data = state.get("webhook_data")

    deployer_email = deployer_data.get("email") or deploy_tool_data.get("email") or deploy_tool_data.get("personal_email")
    if not deployer_email and user_id and user_id != 'default_user':
        try:
            from tools.services.user_service import UserService
            deployer_email = UserService.get_user_email(user_id)
        except Exception:
            pass
    deployer_name = deployer_data.get("name") or deployer_data.get("user_id") or user_id

    # 2. Build effective description with confirmed tasks appended
    effective_description = tool.description
    if getattr(tool, 'tasks', None) and tool.tasks.strip():
        effective_description += f"\n\nConfirmed Step-by-Step Execution Tasks:\n{tool.tasks.strip()}"

    # 3. Ordered Tool Selection via High Reasoning LLM (ignoring input files)
    decision = ToolCatalogManager.decide_required_tools(
        description=effective_description,
    )
    selected_tools = decision.get("selected_tools") or []
    # Ensure image_extractor / image_ocr / document_extractor are excluded from destination action tools
    selected_tools = [t for t in selected_tools if t not in ["image_extractor", "image_ocr", "document_extractor"]]

    if not selected_tools:
        # Fallback to data_response if no specific action tools matched
        selected_tools = ["data_response"]

    # 4. Resolve OAuth if required (tool requires oauth, google products present, or deployment email_service == 'gmail')
    auth_token = None
    has_non_gmail_google = any(
        str(p).lower().strip() not in ['gmail', 'mail', 'email', 'none', '']
        for p in (getattr(tool, 'google_products', []) or [])
    )
    deploy_email_gmail = (
        (deploy_tool_data or {}).get("email_service") == "gmail"
        or (deploy_tool_data or {}).get("email_channel_choice") == "oauth"
    )
    needs_oauth_exec = bool(tool.requires_oauth and tool.oauth_provider != 'none') or has_non_gmail_google or deploy_email_gmail
    target_oauth_provider = tool.oauth_provider if (tool.oauth_provider and tool.oauth_provider != 'none') else 'google'

    if needs_oauth_exec:
        candidate_uids = [user_id, tool.author_id] if user_id else [tool.author_id]
        for c_uid in candidate_uids:
            if not c_uid:
                continue
            success, token_val, _ = OAuthService.get_or_refresh_token(user_id=c_uid, provider=target_oauth_provider)
            if success and token_val:
                auth_token = token_val
                break

    app_logger.blueInfo("Node 1: Selected general tools for '%s': %s", tool.title, selected_tools)
    app_logger.redInfo("Node 1 Tool Selector reason", details={"selected_tools": selected_tools, "reason": decision.get("reason", "")})
    node_tool_selector_log.info(
        f"Selected general tools for '{tool.title}'",
        selected_tools=selected_tools,
        reason=decision.get("reason", ""),
        **_node_ctx(state),
    )

    out_payload = {
        "tool_slug": tool.slug,
        "selected_tools": selected_tools,
        "auth_token": auth_token,
        "deploy_tool_data": deploy_tool_data,
        "webhook_data": webhook_data,
        "deployer_data": deployer_data,
        "tool_owner_data": tool_owner_data,
        "google_products": getattr(tool, "google_products", []) if tool else [],
        "add_gmail_oauth_flag": getattr(tool, "add_gmail_oauth_flag", False) if tool else False,
        "drive_file_mode": (deploy_tool_data or {}).get("drive_file_mode"),
        "google_auth_mode": (deploy_tool_data or {}).get("drive_file_mode") or (deploy_tool_data or {}).get("google_auth_mode") or (getattr(tool, "google_auth_mode", None) if tool else None) or "none",
        # Backward compatibility aliases:
        "user_details": deployer_data,
        "user_tool_data": deploy_tool_data,
        "messages": [
            {
                "role": "assistant",
                "content": f"Node 1: Evaluated AI-tool description. Selected ordered general tools: {selected_tools}. Reason: {decision.get('reason', '')}",
            }
        ],
    }

    if state.get("is_app_execution"):
        tools_str = ", ".join(selected_tools) if selected_tools else "Standard pipeline"
        NotificationService.broadcast_step_progress(
            user_id=state.get("user_id"),
            tool_title=tool.title if tool else f"Tool #{tool_id}",
            step_name="Step 1: Pipeline Configuration",
            details=f"Selected workflow tools: {tools_str}",
            status="completed",
            step_index=1,
            total_steps=4,
        )

    return out_payload


def format_sheet_planner_context(raw_context: str, max_columns_threshold: int = 6) -> str:
    """
    Processes and optimizes Google Sheet context for the LLM planner:
    Checks if the spreadsheet has a high number of columns (>= max_columns_threshold).
    If so, retains only 1 row of data/sample instructions and drops any extra rows.
    """
    if not raw_context or not raw_context.strip():
        return ""

    text = raw_context.strip()
    lines = text.splitlines()

    col_count = 0
    for line in lines:
        if "Exact Column Headers (" in line and "columns" in line:
            try:
                match = re.search(r'Exact Column Headers \((\d+)\s+columns', line)
                if match:
                    col_count = int(match.group(1))
            except Exception:
                pass
            break

    # If wide table with many columns, keep only 1 row data/sample and drop other ones
    if col_count >= max_columns_threshold:
        filtered_lines = []
        for line in lines:
            line_lower = line.lower().strip()
            # Drop extra sample rows or multi-row repetitions
            if any(marker in line_lower for marker in ["row 2:", "row 3:", "sample row 2", "sample row 3", "second row"]):
                continue
            filtered_lines.append(line)

        filtered_lines.append(f"\n[Sheet Context Rule]: Table has {col_count} columns (wide table). Keep and output exactly 1 row of data in values; drop other rows.")
        return "\n".join(filtered_lines)

    return text


def context_creator_node(state: AgentState) -> Dict[str, Any]:
    """
    Node 2 (Context Creator):
    Evaluates input files/documents against tool description and confirmed tasks using LLM reasoning.
    Determines whether each input file should be:
    - 'extraction': extract text/tabular content via OCR/Document Extractor to provide context for downstream tools.
    - 'email_attach': attach the file directly to outgoing email(s).
    - ignored if neither condition is satisfied.
    Executes required extractions, deletes extraction-only files immediately from disk,
    retains email_attach files, and populates extracted_context and email_attachments in AgentState.
    """
    if state.get("error"):
        return {}

    tool_id = state["tool_id"]
    try:
        tool = CustomTool.objects.get(pk=tool_id)
    except CustomTool.DoesNotExist:
        return {"error": f"Tool #{tool_id} does not exist."}

    raw_docs = state.get("documents")
    if not raw_docs:
        raw_docs = (state.get("input_data") or {}).get("documents")

    # Flatten and normalize documents from dict/list structure to handle both single and multiple files per key
    flat_docs: List[Dict[str, Any]] = []
    if isinstance(raw_docs, dict):
        for key, val in raw_docs.items():
            if isinstance(val, list):
                for item in val:
                    if isinstance(item, dict):
                        doc_item = dict(item)
                        doc_item.setdefault("input_key", key)
                        doc_item.setdefault("field_name", key)
                        flat_docs.append(doc_item)
            elif isinstance(val, dict):
                doc_item = dict(val)
                doc_item.setdefault("input_key", key)
                doc_item.setdefault("field_name", key)
                flat_docs.append(doc_item)
    elif isinstance(raw_docs, list):
        for idx, item in enumerate(raw_docs):
            if isinstance(item, dict):
                doc_item = dict(item)
                doc_item.setdefault("input_key", item.get("field_name") or f"file_{idx+1}")
                doc_item.setdefault("field_name", item.get("field_name") or f"file_{idx+1}")
                flat_docs.append(doc_item)

    if flat_docs:
        state["documents"] = raw_docs
        app_logger.blueInfo("Node 2 (Context Creator): %d input document(s) detected", len(flat_docs))
        app_logger.redInfo(
            "Node 2 Context Creator input files",
            details={
                "documents": [
                    {
                        "input_key": d.get("input_key"),
                        "file_name": d.get("file_name"),
                        "file_type": d.get("file_type"),
                        "field_name": d.get("field_name"),
                        "file_path": d.get("file_path"),
                    }
                    for d in flat_docs
                ]
            },
        )
    else:
        app_logger.blueInfo("Node 2 (Context Creator): No input files detected")
        node_context_creator_log.info("No input files detected", **_node_ctx(state))
        return {
            "extracted_context": "",
            "email_attachments": [],
            "messages": [
                {"role": "assistant", "content": "Node 2: Context Creator checked input files. None detected."}
            ]
        }

    company = getattr(settings, 'COMPANY_NAME', 'BodhixTech')
    effective_description = tool.description
    if getattr(tool, 'tasks', None) and tool.tasks.strip():
        effective_description += f"\n\nConfirmed Step-by-Step Execution Tasks:\n{tool.tasks.strip()}"

    docs_summary = [
        {
            "input_key": d.get("input_key") or d.get("field_name") or "file",
            "field_name": d.get("field_name") or d.get("input_key") or "file",
            "original_name": d.get("original_name") or d.get("name") or d.get("file_name"),
            "file_name": d.get("file_name"),
            "file_path": d.get("file_path"),
            "file_type": d.get("file_type"),
        }
        for d in flat_docs
    ]

    eval_prompt = f"""You are the Master Agent Context Creator for {company}.
Analyze the user's tool instructions and the provided input files to decide how each file must be processed.

AI-Tool Title: {tool.title}
AI-Tool Description & Tasks:
"{effective_description}"

Input Files Provided:
{json.dumps(docs_summary, indent=2)}

Your Goal:
Determine for EACH input file whether:
1. "extraction": The tool needs to read, OCR, or extract text, numbers, receipt items, invoice data, or document contents from the file so that subsequent tools (e.g. generating email body, writing spreadsheet rows, API payloads) can use that extracted text as context.
2. "email_attach": The tool needs to attach the actual file as an email attachment when sending an email (e.g. "email the attached document to client", "forward receipt as attachment").
3. If an input file is NOT needed for extraction and NOT needed as an email attachment according to the tool description and tasks, DO NOT include it in either list (it will be safely ignored).

Return ONLY a valid JSON object matching this exact schema:
{CONTEXT_CREATOR_FORMAT_STR}
"""
    try:
        llm_res = LLMRouter.route_completion(
            messages=[
                {"role": "system", "content": "You are a production workflow context planner. Return valid JSON only."},
                {"role": "user", "content": eval_prompt}
            ],
            json_mode=True,
            temperature=0.1,
            tier="reasoning",
        )
        if isinstance(llm_res, dict):
            decision_data = llm_res
        else:
            decision_data = json.loads(str(llm_res))
    except Exception as llm_err:
        app_logger.blueError("Context Creator LLM reasoning error: %s; defaulting to extraction", llm_err)
        app_logger.redError("Context Creator LLM error trace", exc=llm_err)
        node_context_creator_log.exception(llm_err, "Context Creator LLM reasoning error; defaulting to extraction", **_node_ctx(state))
        decision_data = {
            "extraction": docs_summary,
            "email_attach": [],
            "reasoning": f"Fallback: extraction defaulted due to: {llm_err}"
        }

    extraction_items = decision_data.get("extraction") or []
    email_attach_items = decision_data.get("email_attach") or []

    app_logger.blueInfo(
        "Node 2 (Context Creator): %d file(s) to extract, %d file(s) to attach",
        len(extraction_items),
        len(email_attach_items),
    )
    app_logger.redInfo(
        "Context Creator plan details",
        details={
            "files_to_extract": [item.get("file_name") for item in extraction_items],
            "files_to_attach": [item.get("file_name") for item in email_attach_items],
            "reasoning": decision_data.get("reasoning", ""),
        },
    )

    email_attach_paths = set(
        str(item.get("file_path")) for item in email_attach_items if item.get("file_path")
    )

    extracted_sections = []

    for item in extraction_items:
        f_path = str(item.get("file_path", "")).strip()
        f_name = item.get("file_name") or (Path(f_path).name if f_path else "document")
        f_type = item.get("file_type") or FileUploadService.determine_file_type(f_path)

        if not f_path or not os.path.exists(f_path):
            continue

        extracted_text = ""
        try:
            if f_type == "image":
                ocr_res = ImageExtractorTool.extract_from_image(f_path, cleanup=False)
                extracted_text = ocr_res.get("extracted_text") or ocr_res.get("text") or ""
                app_logger.blueInfo("Node 2 (Context Creator): extracted image text (%d chars)", len(extracted_text))
                app_logger.redInfo("Extracted image '%s' via %s", f_name, ocr_res.get('engine', 'package'))
            elif f_type in ["pdf", "csv", "document", "text"]:
                with open(f_path, "rb") as f:
                    file_bytes = f.read()
                ext = Path(f_path).suffix.lstrip('.').lower() or "txt"
                doc_res = DocumentExtractorTool.extract(file_bytes, ext)
                extracted_text = doc_res.get("text") or ""
            else:
                with open(f_path, "rb") as f:
                    file_bytes = f.read()
                ext = Path(f_path).suffix.lstrip('.').lower() or "txt"
                doc_res = DocumentExtractorTool.extract(file_bytes, ext)
                extracted_text = doc_res.get("text") or ""
        except Exception as ex_err:
            app_logger.blueError("Document extraction error: %s", ex_err)
            app_logger.redError("Extraction error for '%s'", f_path, exc=ex_err)
            node_context_creator_log.exception(ex_err, "Document extraction error", file_name=f_name, file_type=f_type, **_node_ctx(state))
            extracted_text = f"[Extraction error: {ex_err}]"

        if extracted_text.strip():
            extracted_sections.append(
                f"=== Content from {f_name} ({f_type}) ===\n{extracted_text.strip()}"
            )

        # File cleanup rule:
        # If the file is NOT marked for email_attach, delete it immediately from disk!
        if f_path not in email_attach_paths:
            FileUploadService.cleanup_file(f_path)

    final_extracted_context = "\n\n".join(extracted_sections).strip()
    final_email_attachments = list(email_attach_paths)

    app_logger.blueInfo(
        "Node 2 (Context Creator) finished: %d extracted, %d attached",
        len(extraction_items),
        len(final_email_attachments),
    )
    node_context_creator_log.info(
        "Context Creator finished",
        extracted_count=len(extraction_items),
        attachments_count=len(final_email_attachments),
        extracted_length=len(final_extracted_context),
        **_node_ctx(state),
    )
    app_logger.redInfo(
        "Context Creator output details",
        details={
            "extracted_length": len(final_extracted_context),
            "extracted_context": final_extracted_context,
            "email_attachments": final_email_attachments,
            "reasoning": decision_data.get("reasoning", ""),
        },
    )

    return {
        "extracted_context": final_extracted_context,
        "email_attachments": final_email_attachments,
        "messages": [
            {
                "role": "assistant",
                "content": (
                    f"Node 2 (Context Creator): Extracted content from {len(extraction_items)} document(s). "
                    f"Designated {len(final_email_attachments)} attachment(s) for email. "
                    f"Reasoning: {decision_data.get('reasoning', '')}"
                )
            }
        ]
    }


def tool_planner_node(state: AgentState) -> Dict[str, Any]:
    """
    Node 3 (Tool Planner):
    Receives the ordered tools list from Node 1, their exact schemas & tool-specific schema mapping instructions
    from the general tools registry, and all standardized context data (deploy_tool_data, webhook_data,
    deployer_data, tool_owner_data, extracted_context, email_attachments) with their official descriptions.
    Instructs the High Reasoning LLM to return a structured array of tool execution plans ('execution_plans')
    matching each tool's schema in the exact same sequence.
    """
    if state.get("error"):
        return {}

    tool_id = state["tool_id"]
    selected_tools = state.get("selected_tools", [])
    
    # 4 standardized data fields with descriptions
    deploy_tool_data = state.get("deploy_tool_data") if state.get("deploy_tool_data") is not None else (state.get("user_tool_data") or {})
    webhook_data = state.get("webhook_data") if state.get("webhook_data") is not None else state.get("input_data", {}).get("webhook_payload", {})
    deployer_data = state.get("deployer_data") if state.get("deployer_data") is not None else (state.get("user_details") or {})
    tool_owner_data = state.get("tool_owner_data") or {}
    data_descriptions = state.get("data_descriptions") or DATA_DESCRIPTIONS

    try:
        tool = CustomTool.objects.get(pk=tool_id)
    except CustomTool.DoesNotExist:
        return {"error": f"Tool #{tool_id} does not exist."}

    # Retrieve exact schemas and tool-specific instructions dynamically for the selected tools
    tools_schemas_str = ToolCatalogManager.get_tools_schemas_for_planner(selected_tools)
    company = getattr(settings, 'COMPANY_NAME', 'BodhixTech')

    sheet_context_section = ""
    if "write_sheet" in selected_tools:
        from tools.services.sheets_service import get_sheet_planner_context
        caller_uid = state.get("user_id") or deployer_data.get("user_id")
        deployment_id = state.get("deployment_id") or deploy_tool_data.get("deployment_id")
        raw_sheet_context = get_sheet_planner_context(
            deploy_tool_data=deploy_tool_data,
            user_id=caller_uid,
            deployment_id=deployment_id,
        )
        sheet_context_section = format_sheet_planner_context(raw_sheet_context)

    extracted_context = (state.get("extracted_context") or "").strip()
    # Apply length limit only if content is too large (over 4000 characters), otherwise keep it untouched
    if len(extracted_context) > 4000:
        extracted_context = extracted_context[:4000] + "\n... [Extracted text truncated due to length limit]"

    email_attachments = state.get("email_attachments") or []

    ocr_context_section = ""
    if extracted_context:
        ocr_context_section = f"\n=== Document Text ===\n{extracted_context}\n"

    if email_attachments and "send_email" in selected_tools:
        ocr_context_section += f"\nAttachments for send_email: {json.dumps(email_attachments)}\n"

    effective_description = tool.description
    if getattr(tool, 'tasks', None) and tool.tasks.strip():
        effective_description += f"\nTasks: {tool.tasks.strip()}"

    app_logger.blueInfo("Planner building context for '%s' (Tool #%s)", tool.title, tool_id)
    app_logger.redInfo(
        "Planner context data (OCR=%d chars)",
        len(extracted_context),
        details={
            "ocr_content_length": len(extracted_context),
            "deploy_tool_data": deploy_tool_data,
            "webhook_data": webhook_data,
            "deployer_data": deployer_data,
            "tool_owner_data": tool_owner_data,
        },
    )

    deploy_str = json.dumps(deploy_tool_data, default=str, indent=2)
    webhook_str = json.dumps(webhook_data, default=str, indent=2) if webhook_data is not None else "{}"
    deployer_str = json.dumps(deployer_data, default=str, indent=2)
    owner_str = json.dumps(tool_owner_data, default=str, indent=2)

    email_sender_ids = (
        state.get("email_sender_ids")
        or (deploy_tool_data or {}).get("email_sender_ids")
        or EmailService.get_sender_ids_payload()
    )
    email_senders_section = ""
    if "send_email" in selected_tools:
        email_senders_section = (
            "\n=== Available Email Sender IDs ===\n"
            f"{json.dumps(email_sender_ids, default=str, indent=2)}\n"
            "Sender Selection Rule: According to the context of the email subject and body you are creating for `send_email`, "
            "select the appropriate sender email ID from the options above and pass it in `from_email` "
            "(if uncertain or no sender matches, use `default_sender` / info email ID).\n"
        )

    planner_prompt = f"""You are the Master Agent Execution Planner for {company}.
Ordered Tools to execute: {json.dumps(selected_tools)}

=== Tool Schemas & Rules ===
{tools_schemas_str}
{sheet_context_section}
{ocr_context_section}
{email_senders_section}

=== Context Data ===
Title: {tool.title}
Instructions: {effective_description.strip()}

deploy_tool_data:
{deploy_str}

webhook_data:
{webhook_str}

deployer_data:
{deployer_str}

tool_owner_data:
{owner_str}

=== Output Instructions ===
Return a valid JSON object with 'execution_plans' matching the exact tool schemas in order, plus a 'summary':
{{
  "execution_plans": [
    {{
      "tool": "<tool_name>",
      "execution_mode": "<mode>",
      "items": [ ... ]
    }}
  ],
  "summary": "<Short execution summary>"
}}
"""
    try:
        plan_raw = LLMRouter.route_completion(
            messages=[
                {"role": "system", "content": "You are a production agent execution planner. Return valid JSON only following the exact schemas provided."},
                {"role": "user", "content": planner_prompt}
            ],
            json_mode=True,
            temperature=0.1,
            tier="reasoning",
        )
        data = plan_raw if isinstance(plan_raw, dict) else json.loads(str(plan_raw))

        deploy_tool_data = state.get("deploy_tool_data") or {}
        requires_hitl = bool(deploy_tool_data.get("requires_hitl", state.get("requires_hitl", False)))
        execution_plans = data.get("execution_plans") or []
        if not isinstance(execution_plans, list) or len(execution_plans) == 0:
            raise GeneralToolsError("LLM planner returned an empty or invalid execution_plans list.")

        # Log what LLM returned for each planned tool
        for plan in execution_plans:
            plan_tool = plan.get("tool")
            items = plan.get("items", [])
            app_logger.redInfo(
                "Node 2 Tool Planner output for [%s] (Mode=%s, Items=%d)",
                plan_tool,
                plan.get("execution_mode"),
                len(items),
                details=plan,
            )

    except Exception as plan_err:
        node_tool_planner_log.exception(
            plan_err,
            "LLM execution planning failed",
            selected_tools=selected_tools,
            **_node_ctx(state),
        )
        app_logger.log_critical(
            message=f"LLM execution planning failed: {str(plan_err)}",
            category="llm_error",
            exc=plan_err,
            tool=tool,
            deploy_tool_data=deploy_tool_data,
            webhook_data=webhook_data,
            deployer_data=deployer_data,
            tool_owner_data=tool_owner_data,
            execution_context={"node": "tool_planner_node", "selected_tools": selected_tools}
        )
        return {
            "error": f"LLM execution planning failed: {str(plan_err)}",
            "messages": [
                {
                    "role": "assistant",
                    "content": f"LLM execution planning failed: {str(plan_err)}",
                }
            ],
        }

    app_logger.blueInfo(
        "Node 2 (Tool Planner): generated %d plan(s): %s (HITL=%s)",
        len(execution_plans),
        [p.get("tool") for p in execution_plans],
        requires_hitl,
    )
    node_tool_planner_log.info(
        f"Generated {len(execution_plans)} execution plan(s)",
        plans=[p.get("tool") for p in execution_plans],
        requires_hitl=requires_hitl,
        **_node_ctx(state),
    )

    if state.get("is_app_execution"):
        NotificationService.broadcast_step_progress(
            user_id=state.get("user_id"),
            tool_title=tool.title if tool else f"Tool #{tool_id}",
            step_name="Step 3: Plan Generation",
            details=f"Prepared {len(execution_plans)} execution plan(s) matching schema parameters.",
            status="completed",
            step_index=3,
            total_steps=4,
        )

    return {
        "execution_plans": execution_plans,
        "planned_action": execution_plans[0] if execution_plans else {},
        "requires_hitl": requires_hitl,
        "deploy_tool_data": deploy_tool_data,
        "webhook_data": webhook_data,
        "deployer_data": deployer_data,
        "tool_owner_data": tool_owner_data,
        "messages": [
            {
                "role": "assistant",
                "content": f"Node 2: Prepared {len(execution_plans)} execution plan(s) matching general tool schemas in order: {[p.get('tool') for p in execution_plans]}. HITL: {requires_hitl}.",
            }
        ],
    }


def hitl_gatekeeper(state: AgentState) -> Dict[str, Any]:
    """
    Node 3 (HITL Gatekeeper):
    Checks if human approval is required by HITL policy.
    If requires_hitl is True and state is not yet approved, summarizes the planned
    general tools and dispatches real-time WebSocket and email approval notifications.
    """
    if state.get("error"):
        return {"approval_status": "rejected"}

    deploy_tool_data = state.get("deploy_tool_data") or {}
    requires_hitl = bool(deploy_tool_data.get("requires_hitl", state.get("requires_hitl", False)))
    current_status = state.get("approval_status", "pending")

    app_logger.blueInfo("Node 3 (HITL Gatekeeper): requires_hitl=%s, status='%s'", requires_hitl, current_status)
    node_hitl_gatekeeper_log.info(
        "Checking HITL policy",
        requires_hitl=requires_hitl,
        approval_status=current_status,
        **_node_ctx(state),
    )

    if requires_hitl and current_status != "approved":
        tool_id = state["tool_id"]
        tool = CustomTool.objects.filter(pk=tool_id).first()
        tool_title = tool.title if tool else f"Tool #{tool_id}"
        user_id = state.get("user_id") or (tool.author_id if tool else "system")

        execution_plans = state.get("execution_plans", [])
        plan_summaries = []
        for p in execution_plans:
            t_name = p.get("tool", "unknown")
            count = len(p.get("items", []))
            plan_summaries.append(f"{t_name} ({count} items)")

        details = f"Authorization required: {', '.join(plan_summaries) if plan_summaries else 'planned actions'}"

        app_logger.blueInfo("Node 3 (HITL Gatekeeper): halted for '%s'; awaiting approval", tool_title)
        app_logger.redInfo("HITL halt details", details={"details": details})

        # Resolve target recipient email for HITL notification
        deployer_data = state.get("deployer_data") or {}
        deploy_tool_data = state.get("deploy_tool_data") or {}
        input_data = state.get("input_data") or {}
        webhook_data = state.get("webhook_data") or {}

        hitl_email = (
            deployer_data.get("email")
            or deploy_tool_data.get("user_email")
            or deploy_tool_data.get("personal_email")
            or deploy_tool_data.get("email")
            or deploy_tool_data.get("google_email")
            or input_data.get("user_email")
            or input_data.get("email")
            or input_data.get("deployer_email")
            or input_data.get("personal_email")
        )

        if not hitl_email and isinstance(webhook_data, dict):
            hitl_email = webhook_data.get("email") or webhook_data.get("user_email") or webhook_data.get("deployer_email")

        if not hitl_email and user_id:
            try:
                from tools.models import UserOAuthToken, UserToolDeployment
                tok = UserOAuthToken.objects.filter(user_id=user_id).exclude(account_email="").first()
                if tok and tok.account_email:
                    hitl_email = tok.account_email
                else:
                    dep = UserToolDeployment.objects.filter(user_id=user_id, tool_id=tool_id).exclude(google_email="").order_by("-created_at").first()
                    if dep and dep.google_email:
                        hitl_email = dep.google_email
            except Exception:
                pass

        if not hitl_email and tool and tool.author_id:
            try:
                from tools.models import UserOAuthToken
                tok = UserOAuthToken.objects.filter(user_id=tool.author_id).exclude(account_email="").first()
                if tok and tok.account_email:
                    hitl_email = tok.account_email
            except Exception:
                pass

        actual_thread_id = state.get("thread_id") or str(uuid.uuid4())

        app_logger.redInfo(
            "Node 3 HITL target email=%s thread_id=%s",
            hitl_email or 'system default',
            actual_thread_id,
            details={"details": details},
        )

        NotificationService.broadcast_hitl_notification(
            user_id=user_id,
            thread_id=actual_thread_id,
            tool_id=tool_id,
            tool_title=tool_title,
            details=details,
            input_data=state.get("input_data", {}),
            user_email=hitl_email,
        )

        return {
            "approval_status": "pending",
            "deploy_tool_data": state.get("deploy_tool_data", {}),
            "webhook_data": state.get("webhook_data", {}),
            "deployer_data": state.get("deployer_data", {}),
            "tool_owner_data": state.get("tool_owner_data", {}),
            "thread_id": actual_thread_id,
            "messages": [
                {
                    "role": "assistant",
                    "content": f"Execution halted by HITL policy for tool '{tool_title}'. Awaiting human approval for: {details}.",
                }
            ],
        }

    return {
        "approval_status": current_status,
        "deploy_tool_data": state.get("deploy_tool_data", {}),
        "webhook_data": state.get("webhook_data", {}),
        "deployer_data": state.get("deployer_data", {}),
        "tool_owner_data": state.get("tool_owner_data", {}),
    }


def should_execute(state: AgentState) -> str:
    """
    Conditional edge router:
    - If graph encountered an unrecoverable error or was rejected: route to "end".
    - Otherwise: route to "execute" (tool_executor).
      When requires_hitl is True and approval_status is 'pending', LangGraph will halt
      at interrupt_before=["tool_executor"] so state is checkpointed and human approval awaited.
    """
    if state.get("error") or state.get("approval_status") == "rejected":
        return "end"
    return "execute"


def tool_executor(state: AgentState) -> Dict[str, Any]:
    """
    Node 4 (Tool Executor):
    Sequentially executes the structured execution plans in the exact order returned by Node 2.
    Dynamically invokes each general tool's registered executor handler via ToolCatalogManager.execute_tool.
    Validates each item against the general tool's schema using ToolCatalogManager.validate_tool_plan_item.
    CRITICAL RESILIENCE RULE:
    If any item fails validation or execution, DO NOT terminate or crash the pipeline.
    Log the error, record the failed item (with tool name, item reference, short error message, and data),
    and continue processing remaining items and tools.
    At the end, if any item failed, dispatch a concise error summary alert via email (to user's personal/deployer email)
    and in-app WebSocket notification.
    """
    execution_plans = state.get("execution_plans", [])
    input_data = state.get("input_data", {})
    deploy_tool_data = state.get("deploy_tool_data") or state.get("user_tool_data") or input_data.get("user_tool_data") or input_data.get("user_config") or {}
    webhook_data = state.get("webhook_data") or input_data.get("webhook_payload") or {}
    deployer_data = state.get("deployer_data") or state.get("user_details") or input_data.get("user_details") or {}
    tool_owner_data = state.get("tool_owner_data") or {}

    user_tool_data = deploy_tool_data
    user_details = deployer_data
    user_id = state.get("user_id") or deployer_data.get("user_id", "default_user")
    tool_id = state["tool_id"]
    tool = CustomTool.objects.filter(pk=tool_id).first()
    tool_title = tool.title if tool else f"Tool #{tool_id}"

    executed_results: List[Dict[str, Any]] = []
    failed_items: List[Dict[str, Any]] = []
    total_success_count = 0

    shared_context: Dict[str, Any] = {
        "tool_title": tool_title,
        "tool_id": tool_id,
        "deployment_id": state.get("deployment_id") or (deploy_tool_data or {}).get("deployment_id"),
        "user_id": user_id,
        "deploy_tool_data": deploy_tool_data,
        "webhook_data": webhook_data,
        "deployer_data": deployer_data,
        "tool_owner_data": tool_owner_data,
        "user_details": user_details,
        "user_tool_data": user_tool_data,
        "input_data": input_data,
        "drive_file_mode": state.get("drive_file_mode") or (deploy_tool_data or {}).get("drive_file_mode"),
        "google_auth_mode": state.get("drive_file_mode") or state.get("google_auth_mode") or getattr(tool, "google_auth_mode", "none"),
        "add_gmail_oauth_flag": state.get("add_gmail_oauth_flag", False) or getattr(tool, "add_gmail_oauth_flag", False),
        "google_products": state.get("google_products", []) or getattr(tool, "google_products", []),
        "tool": tool,
    }

    app_logger.blueInfo("Node 4 (Tool Executor): running %d execution plan(s) for '%s'", len(execution_plans), tool_title)
    app_logger.redInfo("Node 4 plans", details={"plans": [p.get("tool") for p in execution_plans]})

    for plan in execution_plans:
        tool_name = plan.get("tool")
        execution_mode = plan.get("execution_mode", "single")
        items = plan.get("items", [])

        plan_item_results: List[Dict[str, Any]] = []

        for idx, item in enumerate(items, 1):
            item_ref = (
                item.get("client_identifier")
                or item.get("to_email")
                or item.get("url")
                or item.get("item_reference")
                or f"Item #{idx}"
            )

            app_logger.redInfo(
                "Node 4 [%s] executing item %d/%d (Ref=%s)",
                tool_name,
                idx,
                len(items),
                item_ref,
                details=item,
            )

            # 1. Schema & Required Field Validation on General Tool level
            is_valid, val_err = ToolCatalogManager.validate_tool_plan_item(tool_name, item)
            if not is_valid:
                app_logger.blueError("Validation failed for tool '%s': %s", tool_name, val_err)
                app_logger.redError("Validation failed for tool '%s' on item '%s': %s", tool_name, item_ref, val_err)
                app_logger.log_critical(
                    message=f"Validation failed for tool '{tool_name}' on item '{item_ref}': {val_err}",
                    category="validation_error",
                    tool=tool,
                    tool_name=tool_title,
                    tool_slug=tool.slug if tool else "",
                    deploy_tool_data=deploy_tool_data,
                    webhook_data=webhook_data,
                    deployer_data=deployer_data,
                    tool_owner_data=tool_owner_data,
                    execution_context={
                        "node": "tool_executor",
                        "tool_name": tool_name,
                        "item_ref": str(item_ref),
                        "item_data": item,
                        "error": val_err,
                    }
                )
                failed_items.append({
                    "tool": tool_name,
                    "item_reference": str(item_ref),
                    "error_type": "validation_error",
                    "error_message": val_err,
                    "item_data": item,
                })
                # Do NOT end the process, continue to the next item!
                continue

            # 2. Dynamic Execution per Tool via registered executor handler
            try:
                item_res = ToolCatalogManager.execute_tool(
                    tool_name=tool_name,
                    item=item,
                    context=shared_context,
                )

                plan_item_results.append({
                    "item_reference": item_ref,
                    "success": True,
                    "result": item_res,
                })
                total_success_count += 1
                app_logger.redInfo("Node 4 [%s] SUCCESS on %s", tool_name, item_ref)

            except Exception as item_err:
                app_logger.blueError("Execution failed for tool '%s': %s", tool_name, item_err)
                app_logger.redError(
                    "Execution failed for tool '%s' on item '%s'",
                    tool_name,
                    item_ref,
                    exc=item_err,
                )
                node_tool_executor_log.exception(
                    item_err,
                    f"Tool '{tool_name}' execution failed on item '{item_ref}'",
                    executed_tool=tool_name,
                    item_reference=str(item_ref),
                    **_node_ctx(state),
                )
                error_cat = "email_error" if "email" in str(tool_name).lower() else ("api_error" if "api" in str(tool_name).lower() else "graph_execution")
                app_logger.log_critical(
                    message=f"Execution failed for tool '{tool_name}' on item '{item_ref}': {item_err}",
                    category=error_cat,
                    exc=item_err,
                    tool=tool,
                    tool_name=tool_title,
                    tool_slug=tool.slug if tool else "",
                    deploy_tool_data=deploy_tool_data,
                    webhook_data=webhook_data,
                    deployer_data=deployer_data,
                    tool_owner_data=tool_owner_data,
                    execution_context={
                        "node": "tool_executor",
                        "tool_name": tool_name,
                        "item_ref": str(item_ref),
                        "item_data": item,
                        "error": str(item_err),
                    }
                )
                failed_items.append({
                    "tool": tool_name,
                    "item_reference": str(item_ref),
                    "error_type": "execution_exception",
                    "error_message": str(item_err),
                    "item_data": item,
                })
                # Continue with remaining items!

        executed_results.append({
            "tool": tool_name,
            "execution_mode": execution_mode,
            "items_count": len(items),
            "successful_items": plan_item_results,
        })

    app_logger.blueInfo(
        "Node 4 (Tool Executor) complete for '%s': %d succeeded, %d failed",
        tool_title,
        total_success_count,
        len(failed_items),
    )
    node_tool_executor_log.info(
        f"Tool Executor complete for '{tool_title}'",
        succeeded_count=total_success_count,
        failed_count=len(failed_items),
        plans=[p.get("tool") for p in execution_plans],
        **_node_ctx(state),
    )

    succeeded_details = [
        {"tool": p.get("tool"), "item": r.get("item_reference")}
        for p in executed_results
        for r in p.get("successful_items", [])
    ]
    failed_details = [
        {"tool": f.get("tool"), "item": f.get("item_reference"), "error": f.get("error_message")}
        for f in failed_items
    ]
    app_logger.redInfo(
        "Node 4 Execution Item Breakdown (%d succeeded, %d failed)",
        total_success_count,
        len(failed_items),
        details={"succeeded_items": succeeded_details, "failed_items": failed_details},
    )

    # 3. Post-execution Alert Dispatch if any item failed
    if failed_items:
        deployer_email = (
            deployer_data.get("email")
            or deploy_tool_data.get("personal_email")
            or deploy_tool_data.get("email")
            or getattr(settings, "DEFAULT_FROM_EMAIL", "")
        )
        app_logger.blueInfo("Tool '%s' completed with %d failed item(s); sending failure alert", tool_title, len(failed_items))
        app_logger.redInfo("Dispatching partial failure alert email to %s for '%s'", deployer_email, tool_title)
        NotificationService.broadcast_tool_execution_failure_alert(
            user_id=user_id,
            tool_title=tool_title,
            failed_items=failed_items,
            user_email=deployer_email,
        )

    has_partial_failures = len(failed_items) > 0
    final_status = "completed_with_partial_failures" if has_partial_failures else "completed"

    execution_result = {
        "status": final_status,
        "success": not has_partial_failures,
        "summary": (
            f"Execution completed for '{tool_title}'. "
            f"Tools executed: {len(executed_results)}. "
            f"Successful items: {total_success_count}. "
            f"Failed items: {len(failed_items)}."
        ),
        "executed_plans": executed_results,
        "failed_items": failed_items,
        "executed_at": timezone.now().isoformat(),
    }

    if state.get("is_app_execution"):
        NotificationService.broadcast_step_progress(
            user_id=user_id,
            tool_title=tool_title,
            step_name="Step 4: Execution Completed",
            details=execution_result["summary"],
            status="completed" if not has_partial_failures else "warning",
            step_index=4,
            total_steps=4,
        )

    return {
        "execution_result": execution_result,
        "failed_items": failed_items,
        "approval_status": "completed",
        "deploy_tool_data": deploy_tool_data,
        "webhook_data": webhook_data,
        "deployer_data": deployer_data,
        "tool_owner_data": tool_owner_data,
        "messages": [
            {
                "role": "assistant",
                "content": execution_result["summary"],
            }
        ],
    }


# ---------------------------------------------------------------------------
# 4. Graph Construction and Workflow Runner
# ---------------------------------------------------------------------------
def _traced_node(node_name: str, node_fn):
    """Wraps a LangGraph node in a Sentry span with user_id, tool_id, deployment_id."""
    def _wrapped(state: AgentState):
        ctx = _node_ctx(state)
        set_sentry_trace_context(**ctx)
        span_attrs = {"sentry.op": "ai.graph.node", "node": node_name}
        if ctx.get("user_id"):
            span_attrs["user_id"] = str(ctx["user_id"])
        if ctx.get("tool_id") is not None:
            span_attrs["tool_id"] = str(ctx["tool_id"])
        if ctx.get("deployment_id") is not None:
            span_attrs["deployment_id"] = str(ctx["deployment_id"])
        with sentry_sdk.start_span(name=f"graph_node.{node_name}", attributes=span_attrs):
            return node_fn(state)
    return _wrapped


def build_agent_graph(checkpointer: BaseCheckpointSaver):
    """
    Compiles StateGraph with sequential nodes:
    1. tool_selector: selects ordered list of general tools based on AI-Tool description.
    2. context_creator_node: processes input documents/files (OCR or email attachments).
    3. tool_planner: produces structured array of execution plans matching tool schemas in exact order.
    4. hitl_gatekeeper: intercepts execution for human approval if required by HITL policy.
    5. tool_executor: sequentially executes plans with per-item validation and non-blocking failure alerts.
    """
    workflow = StateGraph(AgentState)

    workflow.add_node("tool_selector", _traced_node("tool_selector", tool_selector_node))
    workflow.add_node("context_creator_node", _traced_node("context_creator_node", context_creator_node))
    workflow.add_node("tool_planner", _traced_node("tool_planner", tool_planner_node))
    workflow.add_node("hitl_gatekeeper", _traced_node("hitl_gatekeeper", hitl_gatekeeper))
    workflow.add_node("tool_executor", _traced_node("tool_executor", tool_executor))

    workflow.add_edge(START, "tool_selector")
    workflow.add_edge("tool_selector", "context_creator_node")
    workflow.add_edge("context_creator_node", "tool_planner")
    workflow.add_edge("tool_planner", "hitl_gatekeeper")
    workflow.add_conditional_edges(
        "hitl_gatekeeper",
        should_execute,
        {
            "execute": "tool_executor",
            "end": END,
        },
    )
    workflow.add_edge("tool_executor", END)

    # Interrupt before tool_executor to enforce HITL
    return workflow.compile(
        checkpointer=checkpointer,
        interrupt_before=["tool_executor"],
    )


class GraphEngine:
    """
    High-level facade to initiate and resume LangGraph executions.
    """

    _checkpointer = None
    _app = None

    @classmethod
    def get_app(cls):
        if cls._app is None:
            cls._checkpointer = DjangoORMCheckpointer()
            cls._app = build_agent_graph(cls._checkpointer)
        return cls._app, cls._checkpointer

    @classmethod
    def run_flow(
        cls,
        tool_id: int,
        input_data: Optional[Dict[str, Any]] = None,
        user_id: Optional[str] = None,
        thread_id: Optional[str] = None,
        *,
        deployment_id: Optional[int] = None,
        deploy_tool_data: Optional[Dict[str, Any]] = None,
        webhook_data: Optional[Any] = None,
        deployer_data: Optional[Dict[str, Any]] = None,
        tool_owner_data: Optional[Dict[str, Any]] = None,
        is_app_execution: bool = False,
    ) -> Dict[str, Any]:
        """
        Runs the agent graph. If interrupted for human approval, returns pending status.
        Maintains standardized 4 data keys (deploy_tool_data, webhook_data, deployer_data, tool_owner_data).
        """
        app, checkpointer = cls.get_app()
        tid = thread_id or str(uuid.uuid4())
        config = {"configurable": {"thread_id": tid}}

        tool = CustomTool.objects.filter(pk=tool_id).first()
        tool_title = tool.title if tool else f"Tool #{tool_id}"

        # Standardize 4 Data Fields
        # 1. tool_owner_data
        if tool_owner_data is None:
            tool_owner_data = {
                "user_id": tool.author_id if tool else "",
                "name": "",
                "email": "",
                "phone": "",
            }

        # 2. deploy_tool_data
        if deploy_tool_data is None:
            deploy_tool_data = (input_data or {}).get("deploy_tool_data") or (input_data or {}).get("user_tool_data") or (input_data or {}).get("user_config")
            if deploy_tool_data is None:
                deploy_tool_data = {
                    k: v for k, v in (input_data or {}).items()
                    if k not in ["webhook_data", "webhook_payload", "deployer_data", "tool_owner_data", "user_details", "user_tool_data", "user_config"]
                }

        # 3. webhook_data
        if webhook_data is None:
            webhook_data = (input_data or {}).get("webhook_data") or (input_data or {}).get("webhook_payload") or {}

        # 4. deployer_data
        eff_user_id = user_id or "default_user"
        if deployer_data is None:
            deployer_data = (input_data or {}).get("deployer_data") or (input_data or {}).get("user_details") or {
                "user_id": eff_user_id,
                "name": (input_data or {}).get("name") or (input_data or {}).get("user_name") or "",
                "email": (input_data or {}).get("user_email") or (input_data or {}).get("email") or (deploy_tool_data or {}).get("personal_email") or "",
                "phone": (input_data or {}).get("phone") or "",
            }

        eff_user_id = user_id or deployer_data.get("user_id") or "default_user"
        if not deployer_data.get("email") and eff_user_id and eff_user_id != "default_user":
            try:
                from tools.services.user_service import UserService
                deployer_data["email"] = UserService.get_user_email(eff_user_id)
            except Exception:
                pass

        user_details = deployer_data
        user_tool_data = deploy_tool_data

        # Resolve input documents if present
        documents = (
            (input_data or {}).get("documents")
            or (webhook_data or {}).get("documents")
            or (deploy_tool_data or {}).get("documents")
            or {}
        )

        if isinstance(input_data, dict) and documents and "documents" not in input_data:
            input_data["documents"] = documents


        app_logger.redInfo(
            "GraphEngine checking documents",
            details={
                "documents": documents,
                "user_id": eff_user_id,
                "tool_id": tool_id,
            },
        )

        resolved_deployment_id = deployment_id or (deploy_tool_data or {}).get("deployment_id")
        set_sentry_trace_context(
            user_id=eff_user_id,
            tool_id=tool_id,
            deployment_id=resolved_deployment_id,
        )

        initial_state: AgentState = {
            "messages": [{"role": "user", "content": f"Run tool {tool_id}"}],
            "tool_id": tool_id,
            "tool_slug": tool.slug if tool else "",
            "user_id": eff_user_id,
            "deployment_id": resolved_deployment_id,
            "thread_id": tid,
            "deploy_tool_data": deploy_tool_data,
            "webhook_data": webhook_data,
            "deployer_data": deployer_data,
            "tool_owner_data": tool_owner_data,
            "data_descriptions": DATA_DESCRIPTIONS,
            "user_details": user_details,
            "user_tool_data": user_tool_data,
            "input_data": input_data or {},
            "requires_hitl": bool((deploy_tool_data or {}).get("requires_hitl", False)),
            "approval_status": "pending",
            "execution_result": None,
            "auth_token": None,
            "prepared_request": None,
            "selected_tools": [],
            "execution_plans": [],
            "planned_action": None,
            "failed_items": [],
            "error": None,
            "add_gmail_oauth_flag": getattr(tool, "add_gmail_oauth_flag", False) if tool else False,
            "google_products": getattr(tool, "google_products", []) if tool else [],
            "drive_file_mode": (deploy_tool_data or {}).get("drive_file_mode"),
            "google_auth_mode": (deploy_tool_data or {}).get("drive_file_mode") or (deploy_tool_data or {}).get("google_auth_mode") or (getattr(tool, "google_auth_mode", None) if tool else None) or "none",
            "email_sender_ids": (deploy_tool_data or {}).get("email_sender_ids") or EmailService.get_sender_ids_payload(),
            "quarantined_assets_verified": False,
            "google_capability_context": None,
            "is_app_execution": is_app_execution,
            "documents": documents,
            "extracted_context": "",
            "email_attachments": [],
        }

        if is_app_execution:
            NotificationService.broadcast_step_progress(
                user_id=eff_user_id,
                tool_title=tool_title,
                step_name="Workflow Initiated",
                details=f"Starting autonomous workflow run for '{tool_title}'...",
                status="started",
                step_index=1,
                total_steps=4,
            )

        app_logger.blueInfo("GraphEngine starting execution for Tool #%s ('%s')", tool_id, tool_title)
        app_logger.redInfo("GraphEngine Thread=%s", tid)
        graph_log.info(
            f"Starting GraphEngine execution for '{tool_title}'",
            user_id=eff_user_id,
            tool_id=tool_id,
            deployment_id=resolved_deployment_id,
            thread_id=tid,
            is_app_execution=is_app_execution,
        )

        try:
            output = app.invoke(initial_state, config=config)
        except Exception as exc:
            app_logger.blueError("Graph invocation failed for Tool #%s: %s", tool_id, exc)
            app_logger.redError("Graph invocation failed for Tool #%s", tool_id, exc=exc)
            graph_log.exception(
                exc,
                f"Graph invocation failed for '{tool_title}'",
                user_id=eff_user_id,
                tool_id=tool_id,
                deployment_id=resolved_deployment_id,
                thread_id=tid,
            )
            app_logger.log_critical(
                message=f"Fatal exception during LangGraph invoke on '{tool_title}': {exc}",
                category="graph_execution",
                exc=exc,
                tool=tool,
                tool_name=tool_title,
                tool_slug=tool.slug if tool else "",
                deploy_tool_data=deploy_tool_data,
                webhook_data=webhook_data,
                deployer_data=deployer_data,
                tool_owner_data=tool_owner_data,
                execution_context={"thread_id": tid, "step": "invoke_initial_state"},
            )
            return {
                "status": "error",
                "thread_id": tid,
                "error": str(exc),
            }

        # Inspect current checkpoint state
        state_snapshot = app.get_state(config)

        # If interrupted before tool_executor
        if state_snapshot.next and "tool_executor" in state_snapshot.next:
            deploy_data = state_snapshot.values.get("deploy_tool_data") or {}
            requires_hitl = bool(deploy_data.get("requires_hitl", state_snapshot.values.get("requires_hitl", False)))
            approval_status = state_snapshot.values.get("approval_status", "pending")

            if requires_hitl and approval_status != "approved":
                app_logger.blueInfo("GraphEngine paused awaiting HITL approval for Tool #%s", tool_id)
                app_logger.redInfo("GraphEngine HITL paused thread=%s", tid, details={"plans": state_snapshot.values.get("execution_plans", [])})
                return {
                    "status": "pending_human_approval",
                    "thread_id": tid,
                    "tool_id": tool_id,
                    "message": "Execution halted awaiting human approval. Notification and email dispatched.",
                    "plans": state_snapshot.values.get("execution_plans", []),
                }
            else:
                # HITL not required (or already approved): continue immediately to tool_executor!
                app_logger.blueInfo("GraphEngine HITL not required; executing tool_executor for Tool #%s", tool_id)
                app_logger.redInfo("GraphEngine continuing to tool_executor thread=%s", tid)
                try:
                    close_old_connections()
                    output = app.invoke(None, config=config)
                except Exception as exc:
                    app_logger.blueError("tool_executor resumption failed for Tool #%s: %s", tool_id, exc)
                    app_logger.redError("tool_executor resumption failed for Tool #%s", tool_id, exc=exc)
                    app_logger.log_critical(
                        message=f"Fatal exception during tool_executor execution on '{tool_title}': {exc}",
                        category="graph_execution",
                        exc=exc,
                        tool=tool,
                        tool_name=tool_title,
                        tool_slug=tool.slug if tool else "",
                        deploy_tool_data=deploy_tool_data,
                        webhook_data=webhook_data,
                        deployer_data=deployer_data,
                        tool_owner_data=tool_owner_data,
                        execution_context={"thread_id": tid, "step": "invoke_tool_executor"},
                    )
                    return {
                        "status": "error",
                        "thread_id": tid,
                        "error": str(exc),
                    }

        if output.get("error"):
            app_logger.blueError("GraphEngine execution returned error for Tool #%s: %s", tool_id, output['error'])
            app_logger.log_critical(
                message=f"Agent workflow error returned on '{tool_title}': {output['error']}",
                category="graph_execution",
                tool=tool,
                tool_name=tool_title,
                tool_slug=tool.slug if tool else "",
                deploy_tool_data=deploy_tool_data,
                webhook_data=webhook_data,
                deployer_data=deployer_data,
                tool_owner_data=tool_owner_data,
                execution_context={"thread_id": tid, "output": output},
            )
            return {
                "status": "error",
                "thread_id": tid,
                "error": output["error"],
            }

        app_logger.blueInfo("GraphEngine execution COMPLETED successfully for Tool #%s", tool_id)
        app_logger.redInfo("GraphEngine completed Thread=%s", tid)
        graph_log.info(
            f"GraphEngine execution COMPLETED for '{tool_title}'",
            user_id=eff_user_id,
            tool_id=tool_id,
            deployment_id=resolved_deployment_id,
            thread_id=tid,
        )

        return {
            "status": "completed",
            "thread_id": tid,
            "result": output.get("execution_result") or {},
        }

    @classmethod
    def resume_flow(cls, thread_id: str, decision: str, feedback: Optional[str] = None) -> Dict[str, Any]:
        """
        Resumes an interrupted graph execution using decision ('approve' or 'reject') and optional user feedback.
        If feedback is provided, refines execution_plans with the LLM before executing tool_executor.
        """
        app, checkpointer = cls.get_app()
        config = {"configurable": {"thread_id": thread_id}}

        state_snapshot = app.get_state(config)
        if not state_snapshot.values:
            app_logger.blueError("GraphEngine resume_flow: no active or interrupted state found")
            app_logger.redError("GraphEngine resume_flow missing state for thread_id=%s", thread_id)
            return {
                "status": "error",
                "message": f"No active or interrupted state found for thread_id {thread_id}",
            }

        decision_clean = decision.lower().strip()
        hitl_resp_val = feedback.strip() if (feedback and feedback.strip()) else ("approved" if decision_clean in ["approve", "approved"] else "rejected")
        snap_ctx = _node_ctx(state_snapshot.values)
        set_sentry_trace_context(**snap_ctx)
        app_logger.blueInfo("GraphEngine resuming workflow with decision '%s'", decision_clean)
        app_logger.redInfo("GraphEngine resume_flow thread=%s feedback=%s", thread_id, bool(feedback))
        graph_log.info(
            f"Resuming workflow with decision '{decision_clean}'",
            feedback_present=bool(feedback),
            **snap_ctx,
        )

        def _persist_job_state(new_status: str, result_val: Any = None, err_val: str = None):
            jobs = WebhookEventJob.objects.filter(thread_id=thread_id)
            for j in jobs:
                j.status = new_status
                j.hitl_response = hitl_resp_val
                wh_data = j.webhook_data if isinstance(j.webhook_data, dict) else {}
                wh_data["hitl_response"] = hitl_resp_val
                j.webhook_data = wh_data
                if result_val is not None:
                    j.result = result_val
                if err_val is not None:
                    j.error_message = err_val
                j.save()

        if decision_clean in ["approve", "approved"]:
            current_plans = state_snapshot.values.get("execution_plans", [])
            effective_plans = current_plans

            # If user provided refinement feedback, adjust plans using LLM
            if feedback and feedback.strip():
                try:
                    company = getattr(settings, 'COMPANY_NAME', 'BodhixTech')
                    refinement_prompt = f"""You are the Master Agent Plan Refiner for {company}.
The user has reviewed the prepared execution plans and provided the following feedback:

=== CURRENT EXECUTION PLANS ===
{json.dumps(current_plans, indent=2)}

=== USER FEEDBACK ===
"{feedback.strip()}"

=== RULES ===
1. Return the same JSON format with updated plans under 'execution_plans'.
2. Modify, remove, or adjust ONLY what the user's feedback specifies (e.g. adjust email recipient/body or remove a specific plan item).
3. If feedback is ambiguous or broadly approves, keep execution_plans unchanged and set status to 'approved'.
4. If feedback broadly declines or requests changes too drastic beyond adjusting plan items, set status to 'rejected'.

Return ONLY valid JSON matching this schema:
{{
  "status": "<approved|rejected>",
  "execution_plans": [ ... ],
  "notes": "<Brief explanation of adjustments made>"
}}
"""
                    res = LLMRouter.route_completion(
                        messages=[
                            {"role": "system", "content": "You are an agent plan refiner. Return valid JSON only."},
                            {"role": "user", "content": refinement_prompt}
                        ],
                        json_mode=True,
                        temperature=0.1,
                        tier="reasoning",
                    )
                    data = res if isinstance(res, dict) else json.loads(str(res))
                    if data.get("status") == "rejected":
                        app.update_state(config, {"approval_status": "rejected"})
                        _persist_job_state(
                            new_status='failed',
                            err_val=data.get("notes") or "Execution declined based on reviewer feedback."
                        )
                        return {
                            "status": "rejected",
                            "thread_id": thread_id,
                            "decision": "rejected",
                            "message": data.get("notes") or "Execution declined based on reviewer feedback.",
                        }
                    if isinstance(data.get("execution_plans"), list) and len(data["execution_plans"]) > 0:
                        effective_plans = data["execution_plans"]
                        app_logger.blueInfo("GraphEngine refined execution plans via user feedback")
                        app_logger.redInfo("Refined plans for thread=%s", thread_id)
                except Exception as ref_err:
                    app_logger.blueError("Feedback plan refinement failed; proceeding with original plans: %s", ref_err)
                    app_logger.redError("Feedback plan refinement error trace", exc=ref_err)

            app.update_state(config, {
                "approval_status": "approved",
                "execution_plans": effective_plans,
            })

            try:
                close_old_connections()
                resumed_output = app.invoke(None, config=config)
                app_logger.blueInfo("GraphEngine resumed execution completed successfully")
                app_logger.redInfo("GraphEngine resumed execution completed for thread %s", thread_id)
                graph_log.info("Resumed execution completed", **snap_ctx)

                # Update associated WebhookEventJob with hitl_response and result
                _persist_job_state(
                    new_status='completed',
                    result_val=resumed_output.get("execution_result") or {}
                )

                return {
                    "status": "completed",
                    "thread_id": thread_id,
                    "decision": "approved",
                    "result": resumed_output.get("execution_result"),
                }
            except Exception as exc:
                app_logger.blueError("GraphEngine resumed execution failed: %s", exc)
                app_logger.redError("GraphEngine resumed execution failed for thread %s", thread_id, exc=exc)
                graph_log.exception(exc, "Resumed execution failed", decision=decision_clean, **snap_ctx)
                app_logger.log_critical(
                    message=f"Fatal exception during resume_flow on thread {thread_id}: {exc}",
                    category="graph_execution",
                    exc=exc,
                    execution_context={"thread_id": thread_id, "decision": decision_clean},
                )
                _persist_job_state(
                    new_status='failed',
                    err_val=str(exc)
                )
                return {
                    "status": "error",
                    "thread_id": thread_id,
                    "error": str(exc),
                }
        else:
            app.update_state(config, {"approval_status": "rejected", "error": "Execution was rejected by user."})
            _persist_job_state(
                new_status='failed',
                err_val="Execution was successfully rejected and will not run."
            )
            app_logger.blueInfo("GraphEngine workflow execution rejected")
            app_logger.redInfo("GraphEngine workflow execution rejected for thread %s", thread_id)
            return {
                "status": "rejected",
                "thread_id": thread_id,
                "decision": "rejected",
                "message": "Execution was successfully rejected and will not run.",
            }
