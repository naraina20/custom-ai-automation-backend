import time
import requests
from typing import Optional, Dict, Any
from django.conf import settings
from decouple import config
from core.logger import app_logger, user_service_log

# In-memory cache for Clerk user details: user_id -> (timestamp, data_dict)
_CLERK_USER_CACHE: Dict[str, tuple[float, Dict[str, Any]]] = {}
_CACHE_TTL_SECONDS = 300  # 5 minutes


class UserService:
    """
    Centralized service for resolving user email and identity details.
    
    Rule:
    1. First, check UserOAuthToken for the user's account_email.
    2. If not found or empty, fetch the user profile from Clerk API
       (https://api.clerk.com/v1/users/{user_id}) using CLERK_SECRET_KEY.
    """

    @staticmethod
    def fetch_clerk_user(user_id: str) -> Optional[Dict[str, Any]]:
        """
        Fetches user details from Clerk REST API with in-memory TTL caching.
        """
        if not user_id or str(user_id).strip() in ['', 'default_user', 'system', 'guest_user']:
            return None

        clean_user_id = str(user_id).strip()

        # Check cache
        now = time.time()
        if clean_user_id in _CLERK_USER_CACHE:
            cached_time, cached_data = _CLERK_USER_CACHE[clean_user_id]
            if now - cached_time < _CACHE_TTL_SECONDS:
                return cached_data

        clerk_secret = (
            getattr(settings, 'CLERK_SECRET_KEY', None)
            or config('CLERK_SECRET_KEY', default='')
        ).strip()

        if not clerk_secret or clerk_secret.startswith('sk_test_...'):
            app_logger.redInfo("CLERK_SECRET_KEY is not configured; skipping Clerk user fetch for %s", clean_user_id)
            return None

        url = f"https://api.clerk.com/v1/users/{clean_user_id}"
        headers = {
            "Authorization": f"Bearer {clerk_secret}",
            "Content-Type": "application/json",
        }

        try:
            resp = requests.get(url, headers=headers, timeout=6)
            if resp.status_code == 200:
                data = resp.json()

                # Extract primary email
                primary_email = ""
                email_addresses = data.get("email_addresses", [])
                primary_email_id = data.get("primary_email_address_id")
                for item in email_addresses:
                    if item.get("id") == primary_email_id:
                        primary_email = item.get("email_address", "")
                        break
                if not primary_email and email_addresses:
                    primary_email = email_addresses[0].get("email_address", "")

                # Extract name
                first_name = (data.get("first_name") or "").strip()
                last_name = (data.get("last_name") or "").strip()
                name = f"{first_name} {last_name}".strip()

                # Extract phone
                phone_numbers = data.get("phone_numbers", [])
                primary_phone_id = data.get("primary_phone_number_id")
                phone = ""
                for p in phone_numbers:
                    if p.get("id") == primary_phone_id:
                        phone = p.get("phone_number", "")
                        break
                if not phone and phone_numbers:
                    phone = phone_numbers[0].get("phone_number", "")

                result = {
                    "user_id": clean_user_id,
                    "email": primary_email,
                    "name": name,
                    "phone": phone,
                    "raw": data,
                }
                _CLERK_USER_CACHE[clean_user_id] = (now, result)
                return result
            else:
                app_logger.blueError("Clerk API user fetch returned status %s", resp.status_code)
                app_logger.redInfo(
                    "Clerk API user fetch returned status %s for user %s: %s",
                    resp.status_code,
                    clean_user_id,
                    resp.text[:200],
                )
                user_service_log.warning("Clerk API user fetch failed", user_id=clean_user_id, status_code=resp.status_code)
                return None
        except Exception as exc:
            app_logger.blueError("Exception fetching Clerk user details: %s", str(exc))
            app_logger.redError("Exception fetching Clerk user details for %s", clean_user_id, exc=exc)
            user_service_log.exception(exc, "Exception fetching Clerk user details", user_id=clean_user_id)
            return None

    @classmethod
    def get_user_email(cls, user_id: str) -> str:
        """
        Attempts to resolve the user's email:
        1. From UserOAuthToken.account_email
        2. Fallback to Clerk API user profile
        """
        if not user_id or str(user_id).strip() in ['', 'default_user', 'system', 'guest_user']:
            return ""

        clean_user_id = str(user_id).strip()

        # Step 1: Try UserOAuthToken
        try:
            from tools.models import UserOAuthToken
            tok = (
                UserOAuthToken.objects
                .filter(user_id=clean_user_id)
                .exclude(account_email__isnull=True)
                .exclude(account_email="")
                .first()
            )
            if tok and tok.account_email:
                return tok.account_email.strip()
        except Exception as e:
            app_logger.redError("Could not lookup UserOAuthToken for user %s", clean_user_id, exc=e)
            user_service_log.exception(e, "Could not lookup UserOAuthToken", user_id=clean_user_id)

        # Step 2: Try Clerk API
        clerk_data = cls.fetch_clerk_user(clean_user_id)
        if clerk_data and clerk_data.get("email"):
            return clerk_data["email"].strip()

        return ""

    @classmethod
    def get_user_details(cls, user_id: str) -> Dict[str, Any]:
        """
        Returns a dictionary with user_id, email, name, and phone.
        Resolves email first from UserOAuthToken then Clerk, and profile metadata from Clerk.
        """
        clean_user_id = str(user_id).strip() if user_id else ""
        if not clean_user_id or clean_user_id in ['default_user', 'system', 'guest_user']:
            return {
                "user_id": clean_user_id or "default_user",
                "email": "",
                "name": "",
                "phone": "",
            }

        # Step 1: Check token email
        token_email = ""
        try:
            from tools.models import UserOAuthToken
            tok = (
                UserOAuthToken.objects
                .filter(user_id=clean_user_id)
                .exclude(account_email__isnull=True)
                .exclude(account_email="")
                .first()
            )
            if tok and tok.account_email:
                token_email = tok.account_email.strip()
        except Exception:
            pass

        # Step 2: Fetch Clerk details
        clerk_data = cls.fetch_clerk_user(clean_user_id) or {}

        email = token_email or clerk_data.get("email", "")
        name = clerk_data.get("name", "")
        phone = clerk_data.get("phone", "")

        return {
            "user_id": clean_user_id,
            "email": email,
            "name": name,
            "phone": phone,
        }

