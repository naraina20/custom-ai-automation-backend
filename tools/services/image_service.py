import os
import re
import uuid
import base64
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union
from django.conf import settings
from core.logger import app_logger, file_upload_log

IMAGE_EXTENSIONS = {'.png', '.jpg', '.jpeg', '.webp', '.bmp', '.tiff', '.gif', '.svg'}
PDF_EXTENSIONS = {'.pdf'}
CSV_EXTENSIONS = {'.csv', '.tsv'}
DOC_EXTENSIONS = {'.doc', '.docx', '.odt', '.rtf'}
TEXT_EXTENSIONS = {'.txt', '.md', '.json', '.xml', '.html', '.htm', '.log'}


class FileUploadService:
    """
    Manages input file uploads, temporary server storage, document classification,
    and automated lifecycle cleanup for AI tool executions.
    - Inspects tool.form_schema to identify input fields of type 'file'.
    - Saves uploaded multipart files or base64 data to temporary folder.
    - Replaces file input values in input_data with canonical local file paths.
    - Classifies file types (image, pdf, csv, document, text) into structured documents list.
    - Cleans up temporary files from disk upon completion.
    """

    @classmethod
    def determine_file_type(cls, file_name_or_path: str) -> str:
        """Determines the document category based on file extension."""
        if not file_name_or_path:
            return "document"
        ext = Path(file_name_or_path).suffix.lower()
        if ext in IMAGE_EXTENSIONS:
            return "image"
        elif ext in PDF_EXTENSIONS:
            return "pdf"
        elif ext in CSV_EXTENSIONS:
            return "csv"
        elif ext in DOC_EXTENSIONS:
            return "document"
        elif ext in TEXT_EXTENSIONS:
            return "text"
        return "document"

    @classmethod
    def get_temp_dir(cls) -> Path:
        """Returns the temporary files storage directory, ensuring it exists."""
        temp_dir = getattr(settings, 'TEMP_TOOL_IMAGES_DIR', None)
        if not temp_dir:
            base_dir = getattr(settings, 'BASE_DIR', Path.cwd())
            media_root = getattr(settings, 'MEDIA_ROOT', None) or (Path(base_dir) / 'media')
            temp_dir = Path(media_root) / 'temp_tool_files'
        temp_dir = Path(temp_dir)
        temp_dir.mkdir(parents=True, exist_ok=True)
        return temp_dir

    @classmethod
    def save_uploaded_file(cls, uploaded_file, user_id: Optional[str] = None) -> str:
        """
        Saves a Django UploadedFile to the temporary directory.
        Preserves the original file extension. Returns the absolute local file system path.
        """
        raw_name = getattr(uploaded_file, 'name', 'upload.bin')
        ext = Path(raw_name).suffix.lower() or '.bin'

        safe_prefix = f"user_{user_id}_" if user_id and user_id != 'default_user' else ""
        unique_name = f"{safe_prefix}{uuid.uuid4().hex[:12]}{ext}"
        target_path = cls.get_temp_dir() / unique_name

        try:
            with open(target_path, 'wb+') as destination:
                for chunk in uploaded_file.chunks():
                    destination.write(chunk)

            abs_path = str(target_path.resolve())
            app_logger.blueInfo("FileUploadService: saved uploaded file")
            app_logger.redInfo("FileUploadService saved '%s' to: %s", raw_name, abs_path)
            file_upload_log.info("Saved uploaded file", user_id=user_id, filename=raw_name)
            return abs_path
        except Exception as exc:
            app_logger.blueError("Failed to save uploaded file: %s", exc)
            app_logger.redError("Failed to save uploaded file trace", exc=exc)
            file_upload_log.exception(exc, "Failed to save uploaded file", user_id=user_id, filename=raw_name)
            raise ValueError(f"Failed to store uploaded file: {str(exc)}")

    @classmethod
    def save_base64_file(cls, b64_input: str, user_id: Optional[str] = None, suggested_name: Optional[str] = None) -> str:
        """
        Decodes a base64 string or data URI and saves it as a file on disk.
        Returns the absolute local file system path.
        """
        data_str = b64_input.strip()
        ext = Path(suggested_name).suffix.lower() if suggested_name else '.png'

        if data_str.startswith("data:") and ";base64," in data_str:
            header, data_str = data_str.split(";base64,", 1)
            mime = header.replace("data:", "").lower()
            mime_map = {
                "image/png": ".png",
                "image/jpeg": ".jpg",
                "image/jpg": ".jpg",
                "image/webp": ".webp",
                "image/bmp": ".bmp",
                "image/tiff": ".tiff",
                "image/gif": ".gif",
                "application/pdf": ".pdf",
                "text/csv": ".csv",
                "text/plain": ".txt",
                "application/json": ".json",
                "application/msword": ".doc",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
            }
            if mime in mime_map:
                ext = mime_map[mime]

        try:
            file_bytes = base64.b64decode(data_str)
        except Exception as exc:
            raise ValueError(f"Invalid base64 data: {str(exc)}")

        safe_prefix = f"user_{user_id}_" if user_id and user_id != 'default_user' else ""
        unique_name = f"{safe_prefix}{uuid.uuid4().hex[:12]}{ext}"
        target_path = cls.get_temp_dir() / unique_name

        try:
            with open(target_path, 'wb') as f:
                f.write(file_bytes)
            abs_path = str(target_path.resolve())
            app_logger.blueInfo("FileUploadService: decoded and saved base64 file")
            app_logger.redInfo("FileUploadService saved base64 file to: %s", abs_path)
            return abs_path
        except Exception as exc:
            app_logger.blueError("Failed to write base64 file to disk: %s", exc)
            app_logger.redError("Failed to write base64 file trace", exc=exc)
            raise ValueError(f"Failed to save base64 file: {str(exc)}")

    @classmethod
    def process_form_files(
        cls,
        tool,
        input_data: Dict[str, Any],
        files: Optional[Any] = None,
        user_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Processes input files from structured dictionaries ({name, type, size, data}),
        arrays of file dictionaries, multipart uploads (single or multiple files), or base64 strings.
        - Identifies fields defined in tool.form_schema as files OR any input field providing file objects/data.
        - Supports multiple files submitted under a single input key (as an array/list or multi-file upload).
        - Saves uploaded files to the temporary storage directory.
        - Removes the raw file payload from input_data so heavy base64 is not passed into LLM prompts.
        - Maps processed files under their original frontend key in input_data["documents"].
        - Returns the documents dictionary mapping {field_name: file_metadata_or_list}.
        """
        documents: Dict[str, Any] = {}
        if not isinstance(input_data, dict):
            return documents

        form_schema = getattr(tool, 'form_schema', {}) or {}
        properties = {}
        if isinstance(form_schema, dict):
            properties = form_schema.get("properties", {}) or {}

        # Collect candidate keys: schema properties + any keys present in files or input_data
        candidate_keys = list(properties.keys())
        if files:
            for fk in files.keys():
                if fk not in candidate_keys:
                    candidate_keys.append(fk)
        for ik in list(input_data.keys()):
            if ik not in candidate_keys and ik != 'documents':
                candidate_keys.append(ik)

        processed_field_names = set()

        for field_name in candidate_keys:
            if field_name in processed_field_names:
                continue

            field_def = properties.get(field_name, {})
            f_type = str(field_def.get("type", "")).lower().strip() if isinstance(field_def, dict) else ""
            f_format = str(field_def.get("format", "")).lower().strip() if isinstance(field_def, dict) else ""

            is_schema_file = (
                f_type in ["file", "image"]
                or f_format in ["file", "image", "document"]
                or any(kw in field_name.lower() for kw in ["file", "image", "doc", "receipt", "invoice", "attachment", "photo", "pdf", "sheet", "csv"])
            )

            # Collect all raw items to process for this field (handling both single file and multiple files)
            raw_items: List[Any] = []
            was_list_input = False

            # 1. Check multipart files
            if files and field_name in files:
                if hasattr(files, 'getlist'):
                    raw_items.extend(files.getlist(field_name))
                else:
                    raw_items.append(files[field_name])

            # 2. Check input_data
            if field_name in input_data:
                val = input_data[field_name]
                if isinstance(val, list):
                    was_list_input = True
                    raw_items.extend(val)
                elif val is not None and val != "":
                    raw_items.append(val)

            doc_entries: List[Dict[str, Any]] = []

            for item in raw_items:
                file_path = None
                orig_name = None

                # 2a. Django UploadedFile object
                if hasattr(item, 'chunks'):
                    orig_name = getattr(item, 'name', field_name)
                    file_path = cls.save_uploaded_file(item, user_id=user_id)

                # 2b. Structured file dictionary from frontend: { name, type, size, data }
                elif isinstance(item, dict):
                    orig_name = item.get("name") or item.get("fileName") or item.get("file_name") or field_name
                    b64_data = item.get("data") or item.get("base64") or item.get("url") or item.get("content")
                    if b64_data and isinstance(b64_data, str) and b64_data.strip():
                        file_path = cls.save_base64_file(b64_data, user_id=user_id, suggested_name=orig_name)
                    elif item.get("file_path") and os.path.exists(item["file_path"]):
                        file_path = str(Path(item["file_path"]).resolve())
                    elif item.get("path") and os.path.exists(item["path"]):
                        file_path = str(Path(item["path"]).resolve())

                # 2c. Base64 string or data URI or local disk path
                elif isinstance(item, str) and item.strip():
                    val_str = item.strip()
                    if val_str.startswith("data:") or (len(val_str) > 200 and re.match(r'^[A-Za-z0-9+/=\s]+$', val_str[:100])):
                        file_path = cls.save_base64_file(val_str, user_id=user_id, suggested_name=field_name)
                        orig_name = Path(file_path).name
                    elif os.path.exists(val_str) and is_schema_file:
                        file_path = str(Path(val_str).resolve())
                        orig_name = Path(file_path).name

                if file_path:
                    file_type = cls.determine_file_type(file_path)
                    file_size = 0
                    try:
                        if os.path.exists(file_path):
                            file_size = os.path.getsize(file_path)
                    except Exception:
                        file_size = 0

                    doc_entries.append({
                        "field_name": field_name,
                        "name": orig_name or Path(file_path).name,
                        "file_name": Path(file_path).name,
                        "original_name": orig_name or Path(file_path).name,
                        "file_path": file_path,
                        "file_type": file_type,
                        "file_size": file_size,
                    })

            if doc_entries:
                processed_field_names.add(field_name)
                # Remove the raw file input field from input_data; keep in input_data["documents"] only
                input_data.pop(field_name, None)

                # If multiple files were provided or the input was sent as a list/array, store list;
                # otherwise store single doc entry for seamless backward compatibility.
                if len(doc_entries) > 1 or was_list_input:
                    documents[field_name] = doc_entries
                else:
                    documents[field_name] = doc_entries[0]

        input_data["documents"] = documents
        if documents:
            total_count = sum(len(v) if isinstance(v, list) else 1 for v in documents.values())
            app_logger.blueInfo("FileUploadService: processed %s input document(s)", total_count)
            app_logger.redInfo(
                "FileUploadService processed %s document(s) across fields %s for '%s'",
                total_count,
                list(documents.keys()),
                getattr(tool, 'title', 'Tool'),
            )
        return documents

    @classmethod
    def resolve_image_input(cls, input_data: Dict[str, Any], files: Optional[Dict[str, Any]] = None, user_id: Optional[str] = None) -> Optional[str]:
        """
        Backward-compatible helper to resolve a single image file path.
        """
        if files:
            first_file = next(iter(files.values()), None)
            if first_file:
                return cls.save_uploaded_file(first_file, user_id=user_id)

        if not input_data or not isinstance(input_data, dict):
            return None

        img_path = input_data.get('image_path') or input_data.get('filepath')
        if img_path and isinstance(img_path, str) and os.path.exists(img_path):
            return str(Path(img_path).resolve())

        for key in ['image', 'image_base64', 'image_data', 'file_base64', 'photo', 'receipt', 'invoice', 'file']:
            val = input_data.get(key)
            if isinstance(val, dict):
                b64 = val.get("data") or val.get("base64")
                if b64 and isinstance(b64, str):
                    return cls.save_base64_file(b64, user_id=user_id, suggested_name=val.get("name"))
            elif isinstance(val, str) and val.strip():
                if val.startswith("data:image/") or (len(val) > 200 and re.match(r'^[A-Za-z0-9+/=\s]+$', val[:100])):
                    return cls.save_base64_file(val, user_id=user_id)
                elif os.path.exists(val):
                    return str(Path(val).resolve())

        return None

    @classmethod
    def cleanup_file(cls, file_path: Optional[str]) -> bool:
        """
        Safely deletes the temporary file from disk once extraction or email delivery is complete.
        """
        if not file_path:
            return False

        try:
            path_obj = Path(file_path)
            if path_obj.exists() and path_obj.is_file():
                path_obj.unlink()
                app_logger.redInfo("FileUploadService deleted temporary file: %s", file_path)
                return True
        except Exception as exc:
            app_logger.blueError("Could not delete temporary file: %s", exc)
            app_logger.redError("Could not delete temporary file '%s'", file_path, exc=exc)
            file_upload_log.exception(exc, "Could not delete temporary file")
            return False

        return False


# Backward compatibility alias
ImageUploadService = FileUploadService
