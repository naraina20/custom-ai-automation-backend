"""
tools/schemas.py

Standardized TypedDict and dictionary schemas for AI tool generation,
input form validation, and capability fallback handling.
"""

import json
from typing import Any, Dict, List, Literal, Optional, TypedDict, Union


# ---------------------------------------------------------------------------
# 1. Form Schema TypedDict Definitions
# ---------------------------------------------------------------------------

class FormPropertySchema(TypedDict, total=False):
    """Schema definition for an individual field inside a tool's form_schema."""
    type: str  # "string", "number", "boolean", "file"
    title: Optional[str]
    description: Optional[str]
    format: Optional[str]  # e.g. "file", "image", "document"
    enum: Optional[List[Any]]
    default: Optional[Any]


class FormSchema(TypedDict):
    """JSON Schema defining the user-facing configuration input parameters for a tool."""
    type: str  # "object"
    properties: Dict[str, FormPropertySchema]
    required: List[str]


# ---------------------------------------------------------------------------
# 2. Tool Generator Response TypedDict Definitions
# ---------------------------------------------------------------------------

class SupportedToolResponse(TypedDict):
    """Structured response produced by LLM schema generator when tool request is supported."""
    fallback_triggered: bool  # False
    fallback_reason: Optional[str]  # None
    fallback_alternatives: List[str]  # []
    add_gmail_oauth_flag: bool
    google_products_detected: List[str]
    google_auth_flow_required: str  # "both" | "gmail" | "drive_workspace" | "none"
    title: str
    description: str
    requires_oauth: bool
    oauth_provider: str  # "google" | "github" | "none"
    requires_hitl: bool
    form_schema: FormSchema


class UnsupportedFallbackResponse(TypedDict):
    """Structured response produced by LLM schema generator when tool request is unsupported."""
    fallback_triggered: bool  # True
    fallback_reason: str
    fallback_alternatives: List[str]
    add_gmail_oauth_flag: bool  # False
    google_products_detected: List[str]
    google_auth_flow_required: str  # "none"
    title: str  # ""
    description: str  # ""
    requires_oauth: bool  # False
    oauth_provider: str  # "none"
    requires_hitl: bool  # False
    form_schema: FormSchema  # EMPTY_FORM_SCHEMA


ToolGeneratorResponse = Union[SupportedToolResponse, UnsupportedFallbackResponse]


# ---------------------------------------------------------------------------
# 3. Canonical Dict Variables (Reusable across views, prompts, and tests)
# ---------------------------------------------------------------------------

EMPTY_FORM_SCHEMA: FormSchema = {
    "type": "object",
    "properties": {},
    "required": [],
}

SAMPLE_FORM_PROPERTY_SCHEMA: Dict[str, Any] = {
    "type": "<string|number|boolean|file>",
    "title": "<Label>",
    "description": "<Field instruction>",
}

UNSUPPORTED_FALLBACK_RESPONSE_SCHEMA: Dict[str, Any] = {
    "fallback_triggered": True,
    "fallback_reason": "<Clear explanation>",
    "fallback_alternatives": [
        "<Alternative option 1>",
        "<Alternative option 2>",
        "<Alternative option 3>",
    ],
    "add_gmail_oauth_flag": False,
    "google_products_detected": ["Gmail"],
    "google_auth_flow_required": "none",
    "title": "",
    "description": "",
    "requires_oauth": False,
    "oauth_provider": "none",
    "requires_hitl": False,
    "form_schema": {
        "type": "object",
        "properties": {},
        "required": [],
    },
}

SUPPORTED_TOOL_RESPONSE_SCHEMA: Dict[str, Any] = {
    "fallback_triggered": False,
    "fallback_reason": None,
    "fallback_alternatives": [],
    "add_gmail_oauth_flag": "<boolean: true|false>",
    "google_products_detected": ["<Product1>", "<Product2>"],
    "google_auth_flow_required": "<both|gmail|drive_workspace|none>",
    "title": "<Concise Tool Title>",
    "description": "<Clear description>",
    "requires_oauth": "<boolean: true|false>",
    "oauth_provider": "<google|github|none>",
    "requires_hitl": False,
    "form_schema": {
        "type": "object",
        "properties": {
            "<param_name>": {
                "type": "<string|number|boolean|file>",
                "title": "<Label>",
                "description": "<Field instruction>",
            }
        },
        "required": ["<list of required param_names>"],
    },
}

DEFAULT_SCHEMA_GENERATOR_DEFAULTS: Dict[str, Any] = {
    "fallback_triggered": False,
    "fallback_reason": None,
    "fallback_alternatives": [],
    "add_gmail_oauth_flag": False,
    "google_products_detected": [],
    "google_auth_flow_required": "none",
    "requires_oauth": False,
    "oauth_provider": "none",
    "form_schema": EMPTY_FORM_SCHEMA,
}

TOOL_GENERATOR_SCHEMAS: Dict[str, Any] = {
    "supported": SUPPORTED_TOOL_RESPONSE_SCHEMA,
    "unsupported": UNSUPPORTED_FALLBACK_RESPONSE_SCHEMA,
    "empty_form_schema": EMPTY_FORM_SCHEMA,
    "defaults": DEFAULT_SCHEMA_GENERATOR_DEFAULTS,
}


# ---------------------------------------------------------------------------
# 4. Formatted JSON Strings for Direct Prompt Injection
# ---------------------------------------------------------------------------

EMPTY_FORM_SCHEMA_STR: str = json.dumps(EMPTY_FORM_SCHEMA)

UNSUPPORTED_FALLBACK_FORMAT_STR: str = json.dumps(UNSUPPORTED_FALLBACK_RESPONSE_SCHEMA, indent=2)

# Formatted string for Supported response with clean literal boolean placeholders
SUPPORTED_TOOL_FORMAT_STR: str = """{
  "fallback_triggered": false,
  "fallback_reason": null,
  "fallback_alternatives": [],
  "add_gmail_oauth_flag": <true|false>,
  "google_products_detected": ["<Product1>", "<Product2>"],
  "google_auth_flow_required": "<both|gmail|drive_workspace|none>",
  "title": "<Concise Tool Title>",
  "description": "<Clear description>",
  "requires_oauth": <true|false>,
  "oauth_provider": "<google|github|none>",
  "requires_hitl": false,
  "form_schema": {
    "type": "object",
    "properties": {
      "<param_name>": {
        "type": "<string|number|boolean|file>",
        "title": "<Label>",
        "description": "<Field instruction>"
      }
    },
    "required": ["<list of required param_names>"]
  }
}"""


# ---------------------------------------------------------------------------
# 5. Context Creator Response Schema Definitions
# ---------------------------------------------------------------------------

class ContextCreatorExtractionItem(TypedDict):
    """Schema for a file designated for text/content extraction in Context Creator Node."""
    file_name: str
    file_path: str
    file_type: str  # "image", "pdf", "csv", "document", "text"
    reason: str


class ContextCreatorEmailAttachItem(TypedDict):
    """Schema for a file designated for direct email attachment in Context Creator Node."""
    file_name: str
    file_path: str
    reason: str


class ContextCreatorResponse(TypedDict):
    """Overall structured response returned by LLM in Context Creator Node."""
    extraction: List[ContextCreatorExtractionItem]
    email_attach: List[ContextCreatorEmailAttachItem]
    reasoning: str


CONTEXT_CREATOR_RESPONSE_SCHEMA: Dict[str, Any] = {
    "extraction": [
        {
            "file_name": "<name>",
            "file_path": "<exact file_path from input>",
            "file_type": "<image|pdf|csv|document|text>",
            "reason": "<why extraction is needed>"
        }
    ],
    "email_attach": [
        {
            "file_name": "<name>",
            "file_path": "<exact file_path from input>",
            "reason": "<why email attachment is needed>"
        }
    ],
    "reasoning": "<Summary of decision>"
}

CONTEXT_CREATOR_FORMAT_STR: str = json.dumps(CONTEXT_CREATOR_RESPONSE_SCHEMA, indent=2)


