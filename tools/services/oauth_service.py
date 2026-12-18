from datetime import timedelta
from typing import Optional, Tuple
import requests
from django.conf import settings
from django.utils import timezone

from core.logger import app_logger, oauth_log
from tools.models import UserOAuthToken
from tools.oauth_constants import (
    PROVIDER_GOOGLE,
    PROVIDER_GITHUB,
    GOOGLE_TOKEN_URL,
    GITHUB_TOKEN_URL,
    GOOGLE_TOKENINFO_URL,
    GOOGLE_REVOKE_URL,
    OAUTH_GRANT_TYPE_REFRESH_TOKEN,
    DEFAULT_TOKEN_EXPIRY_SECONDS,
    DEFAULT_GITHUB_TOKEN_EXPIRY_SECONDS,
    DEFAULT_TOKEN_REQUEST_TIMEOUT,
    DEFAULT_TOKENINFO_REQUEST_TIMEOUT,
    DEFAULT_REVOKE_REQUEST_TIMEOUT,
)


class OAuthService:
    """
    Manages OAuth token lifecycle, validation, and auto-refresh for Google and GitHub.
    """

    GOOGLE_TOKEN_URL = GOOGLE_TOKEN_URL
    GITHUB_TOKEN_URL = GITHUB_TOKEN_URL

    @classmethod
    def get_or_refresh_token(cls, user_id: str, provider: str, live_verify: bool = False) -> Tuple[bool, Optional[str], Optional[str]]:
        """
        Retrieves a valid access token for the given user and provider.
        If live_verify is True (for Google), validates the grant live against Google's tokeninfo API.
        If expired, automatically executes the refresh flow.
        
        Returns:
          (success: bool, access_token: Optional[str], error_message: Optional[str])
        """
        token_record = UserOAuthToken.objects.filter(user_id=user_id, provider=provider).first()
        if not token_record:
            return False, None, f"No OAuth credentials found for user '{user_id}' with provider '{provider}'."

        # If live verification requested for Google, check against Google tokeninfo endpoint
        if provider == PROVIDER_GOOGLE and live_verify:
            is_active, email, scopes, err = cls.verify_and_sync_google_token(token_record)
            if is_active:
                return True, token_record.access_token, None
            return False, None, err or f"Google OAuth authorization was revoked or invalid for user '{user_id}'."

        # If token is still valid, return directly
        if not token_record.is_expired():
            return True, token_record.access_token, None

        # Attempt token refresh
        if not token_record.refresh_token:
            return False, None, f"Access token for provider '{provider}' is expired and no refresh token is stored."

        app_logger.blueInfo("Attempting auto-refresh for expired %s OAuth token", provider)
        app_logger.redInfo("Attempting auto-refresh for expired %s token (User: %s)", provider, user_id)

        try:
            if provider == PROVIDER_GOOGLE:
                success, new_access_token, expires_in, err = cls._refresh_google_token(token_record.refresh_token)
            elif provider == PROVIDER_GITHUB:
                success, new_access_token, expires_in, err = cls._refresh_github_token(token_record.refresh_token)
            else:
                return False, None, f"Unsupported OAuth provider: {provider}"

            if not success or not new_access_token:
                if provider == PROVIDER_GOOGLE and ('invalid_grant' in str(err).lower() or 'revoked' in str(err).lower()):
                    app_logger.blueInfo("Google refresh token revoked; purging token record from DB")
                    app_logger.redInfo("Google refresh token revoked for user %s. Purging token record from DB.", user_id)
                    oauth_log.warning("Google refresh token revoked; purging token record", user_id=user_id, provider=provider)
                    token_record.delete()
                return False, None, err or "Token refresh failed."

            # Update DB record with new token and expiry
            token_record.access_token = new_access_token
            if expires_in:
                token_record.token_expiry = timezone.now() + timedelta(seconds=expires_in)
            else:
                token_record.token_expiry = timezone.now() + timedelta(hours=1)
            token_record.save(update_fields=['access_token', 'token_expiry', 'updated_at'])

            app_logger.blueInfo("Successfully refreshed %s OAuth token", provider)
            app_logger.redInfo("Successfully refreshed %s OAuth token for User %s", provider, user_id)
            oauth_log.info("Successfully refreshed OAuth token", user_id=user_id, provider=provider)
            return True, new_access_token, None

        except Exception as exc:
            app_logger.blueError("Exception during OAuth token refresh for %s: %s", provider, str(exc))
            app_logger.redError("Exception during OAuth token refresh for %s", provider, exc=exc)
            oauth_log.exception(exc, "Exception during OAuth token refresh", user_id=user_id, provider=provider)
            return False, None, f"Exception during token refresh: {str(exc)}"

    @classmethod
    def verify_and_sync_google_token(cls, token_record: UserOAuthToken) -> Tuple[bool, Optional[str], list, Optional[str]]:
        """
        Actively verifies with Google whether the user's OAuth grant is still valid and active.
        If Google reports the grant has been revoked or expired (invalid_token, invalid_grant),
        attempts auto-refresh. If refresh also fails or is revoked, removes the record from the database.

        Returns:
            (is_active: bool, email: Optional[str], granted_scopes: list, error_message: Optional[str])
        """
        if not token_record or not token_record.access_token:
            return False, None, [], "No token found."

        # Step 1: Verify live access token with Google's tokeninfo endpoint
        tokeninfo_url = GOOGLE_TOKENINFO_URL
        try:
            resp = requests.get(tokeninfo_url, params={"access_token": token_record.access_token}, timeout=DEFAULT_TOKENINFO_REQUEST_TIMEOUT)
            if resp.status_code == 200:
                data = resp.json()
                email = data.get("email") or token_record.account_email
                if email and token_record.account_email != email:
                    token_record.account_email = email
                    token_record.save(update_fields=['account_email', 'updated_at'])
                scope_str = data.get("scope", "")
                granted_scopes = scope_str.split() if scope_str else []
                return True, email, granted_scopes, None
        except requests.RequestException as net_err:
            app_logger.blueError("Network failure during Google tokeninfo check: %s", str(net_err))
            app_logger.redError("Google tokeninfo network failure trace", exc=net_err)
            oauth_log.exception(net_err, "Network failure during Google tokeninfo check", user_id=token_record.user_id, provider=PROVIDER_GOOGLE)
            # On transient network error, fallback to local expiry check
            if not token_record.is_expired():
                return True, token_record.account_email, [], None
            return False, token_record.account_email, [], f"Network error checking token with Google: {str(net_err)}"

        # Step 2: Access token rejected by Google (e.g. 400 invalid_token or expired)
        # Attempt refresh if refresh_token is present
        if token_record.refresh_token:
            success, new_access_token, expires_in, refresh_err = cls._refresh_google_token(token_record.refresh_token)
            if success and new_access_token:
                token_record.access_token = new_access_token
                token_record.token_expiry = timezone.now() + timedelta(seconds=expires_in or DEFAULT_TOKEN_EXPIRY_SECONDS)
                token_record.save(update_fields=['access_token', 'token_expiry', 'updated_at'])
                app_logger.blueInfo("Successfully refreshed Google OAuth token during live verification")
                app_logger.redInfo("Refreshed Google OAuth token during live verification (User: %s)", token_record.user_id)
                oauth_log.info("Refreshed Google OAuth token during live verification", user_id=token_record.user_id, provider=PROVIDER_GOOGLE)
                # Try to fetch scopes on newly refreshed token
                try:
                    r2 = requests.get(tokeninfo_url, params={"access_token": new_access_token}, timeout=DEFAULT_TOKENINFO_REQUEST_TIMEOUT)
                    if r2.status_code == 200:
                        d2 = r2.json()
                        scope_str = d2.get("scope", "")
                        return True, token_record.account_email, scope_str.split() if scope_str else [], None
                except Exception:
                    pass
                return True, token_record.account_email, [], None

            app_logger.blueError("Google OAuth refresh failed: %s", refresh_err)
            app_logger.redInfo(
                "Google refresh failed for user '%s' (%s). Refresh error: %s",
                token_record.user_id, token_record.account_email, refresh_err
            )
            oauth_log.error(
                "Google OAuth refresh failed",
                user_id=token_record.user_id,
                provider=PROVIDER_GOOGLE,
                error=refresh_err,
            )

        # Step 3: Google rejected access_token and refresh failed/was revoked
        app_logger.blueInfo("Google access revoked or permanently expired; purging token")
        app_logger.redInfo(
            "Google access revoked/expired for user '%s' (%s). Purging from database.",
            token_record.user_id, token_record.account_email
        )
        oauth_log.warning(
            "Google access revoked or expired; purging token",
            user_id=token_record.user_id,
            provider=PROVIDER_GOOGLE,
        )
        user_id = token_record.user_id
        email = token_record.account_email
        token_record.delete()
        return False, None, [], f"Google access revoked for user '{user_id}' ({email}). Database record deleted."

    @classmethod
    def revoke_google_token(cls, user_id: str) -> Tuple[bool, Optional[str]]:
        """
        Explicitly revokes the token with Google API and purges the record from the database.
        """
        token_record = UserOAuthToken.objects.filter(user_id=user_id, provider=PROVIDER_GOOGLE).first()
        if not token_record and '@' in user_id:
            token_record = UserOAuthToken.objects.filter(account_email=user_id, provider=PROVIDER_GOOGLE).first()

        if not token_record:
            return True, "No active token found in database."

        token_to_revoke = token_record.refresh_token or token_record.access_token
        if token_to_revoke:
            try:
                requests.post(
                    GOOGLE_REVOKE_URL,
                    params={"token": token_to_revoke},
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    timeout=DEFAULT_REVOKE_REQUEST_TIMEOUT
                )
            except Exception as exc:
                app_logger.blueError("Error notifying Google API during token revocation: %s", str(exc))
                app_logger.redError("Google token revocation notification trace", exc=exc)
                oauth_log.exception(exc, "Error notifying Google API during token revocation", user_id=user_id, provider=PROVIDER_GOOGLE)

        token_record.delete()
        app_logger.blueInfo("Successfully revoked and purged Google OAuth credentials")
        app_logger.redInfo("Successfully revoked and purged Google OAuth credentials for user: %s", user_id)
        oauth_log.info("Revoked and purged Google OAuth credentials", user_id=user_id, provider=PROVIDER_GOOGLE)
        return True, "Google account disconnected and credentials removed from database."

    @classmethod
    def _refresh_google_token(cls, refresh_token: str) -> Tuple[bool, Optional[str], Optional[int], Optional[str]]:
        client_id = getattr(settings, 'GOOGLE_OAUTH_CLIENT_ID', '')
        client_secret = getattr(settings, 'GOOGLE_OAUTH_CLIENT_SECRET', '')

        payload = {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": OAUTH_GRANT_TYPE_REFRESH_TOKEN,
        }
        resp = requests.post(cls.GOOGLE_TOKEN_URL, data=payload, timeout=DEFAULT_TOKEN_REQUEST_TIMEOUT)
        if resp.status_code == 200:
            data = resp.json()
            return True, data.get("access_token"), data.get("expires_in", DEFAULT_TOKEN_EXPIRY_SECONDS), None
        return False, None, None, f"Google refresh endpoint returned {resp.status_code}: {resp.text}"

    @classmethod
    def _refresh_github_token(cls, refresh_token: str) -> Tuple[bool, Optional[str], Optional[int], Optional[str]]:
        client_id = getattr(settings, 'GITHUB_OAUTH_CLIENT_ID', '')
        client_secret = getattr(settings, 'GITHUB_OAUTH_CLIENT_SECRET', '')

        payload = {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": OAUTH_GRANT_TYPE_REFRESH_TOKEN,
        }
        headers = {"Accept": "application/json"}
        resp = requests.post(cls.GITHUB_TOKEN_URL, data=payload, headers=headers, timeout=DEFAULT_TOKEN_REQUEST_TIMEOUT)
        if resp.status_code == 200:
            data = resp.json()
            if "access_token" in data:
                return True, data.get("access_token"), data.get("expires_in", DEFAULT_GITHUB_TOKEN_EXPIRY_SECONDS), None
            return False, None, None, data.get("error_description", "Unknown error refreshing GitHub token")
        return False, None, None, f"GitHub refresh endpoint returned {resp.status_code}: {resp.text}"
