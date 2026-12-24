import argparse
import base64
from email.message import EmailMessage
import html
from pathlib import Path
import re
from typing import Optional

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.send",
]

BASE_DIR = Path(__file__).resolve().parent
CLIENT_SECRET_PATH = BASE_DIR / "client_secret.json"
TOKEN_DIR = BASE_DIR / "gmail_tokens"

DEFAULT_ACCOUNT = "suryakirand9@gmail.com"
KNOWN_ACCOUNTS = [
    "suryakirand9@gmail.com",
    "b25bs2234@iitj.ac.in",
    "ncdas293@gmail.com",
]

ACCOUNT_ALIASES = {
    "default": DEFAULT_ACCOUNT,
    "surya": "suryakirand9@gmail.com",
    "suryakirand9": "suryakirand9@gmail.com",
    "suryakirand9@gmail.com": "suryakirand9@gmail.com",
    "iitj": "b25bs2234@iitj.ac.in",
    "college": "b25bs2234@iitj.ac.in",
    "b25bs2234": "b25bs2234@iitj.ac.in",
    "b25bs2234@iitj.ac.in": "b25bs2234@iitj.ac.in",
    "ncdas": "ncdas293@gmail.com",
    "ncdas293": "ncdas293@gmail.com",
    "ncdas293@gmail.com": "ncdas293@gmail.com",
    "narayan": "ncdas293@gmail.com",
    "narayan das": "ncdas293@gmail.com",
    "dad": "ncdas293@gmail.com",
    "father": "ncdas293@gmail.com",
}


def resolve_account(account: Optional[str] = None) -> str:
    if not account or not account.strip():
        return DEFAULT_ACCOUNT
    key = account.strip().lower()
    if key in ACCOUNT_ALIASES:
        return ACCOUNT_ALIASES[key]
    for email in KNOWN_ACCOUNTS:
        if key in email.lower():
            return email
    return key


def _token_path(email: str) -> Path:
    safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", email.lower())
    return TOKEN_DIR / f"token_{safe_name}.json"


def _strip_html(raw_html: str) -> str:
    text = re.sub(r"<(script|style).*?>.*?</\1>", " ", raw_html, flags=re.S | re.I)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</p\s*>", "\n\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _extract_body(payload: dict) -> str:
    mime_type = payload.get("mimeType", "")
    body_data = payload.get("body", {}).get("data")
    parts = payload.get("parts") or []

    if mime_type == "text/plain" and body_data:
        return base64.urlsafe_b64decode(body_data).decode("utf-8", errors="replace").strip()

    if parts:
        # Prefer text/plain over text/html
        for part in parts:
            if part.get("mimeType") == "text/plain" and part.get("body", {}).get("data"):
                return base64.urlsafe_b64decode(part["body"]["data"]).decode("utf-8", errors="replace").strip()
        for part in parts:
            nested = _extract_body(part)
            if nested:
                return nested

    if mime_type == "text/html" and body_data:
        raw_html = base64.urlsafe_b64decode(body_data).decode("utf-8", errors="replace")
        return _strip_html(raw_html)

    return ""


def _header_value(headers: list[dict], name: str) -> str:
    target = name.lower()
    for h in headers:
        if h.get("name", "").lower() == target:
            return h.get("value", "")
    return ""


class Gmail_Handler:
    def __init__(self):
        TOKEN_DIR.mkdir(parents=True, exist_ok=True)
        print("✅ Loaded Gmail_Handler")

    def _get_service(self, account: Optional[str] = None, allow_interactive: bool = False):
        email = resolve_account(account)
        if email not in KNOWN_ACCOUNTS:
            return None, email, (
                f"Unknown Gmail account '{account}'. "
                f"Available accounts: {', '.join(KNOWN_ACCOUNTS)} (default: {DEFAULT_ACCOUNT})."
            )

        token_file = _token_path(email)
        creds = None

        if token_file.exists():
            creds = Credentials.from_authorized_user_file(str(token_file), SCOPES)

        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
                token_file.write_text(creds.to_json(), encoding="utf-8")
            except Exception as e:
                creds = None
                if not allow_interactive:
                    return None, email, (
                        f"Token refresh failed for {email}: {e}. "
                        f"Re-authenticate with: python backend/llm_agent/gmail_handler.py --auth {email}"
                    )

        if not creds or not creds.valid:
            if not allow_interactive:
                return None, email, (
                    f"Account {email} is not authenticated yet. "
                    f"Run: python backend/llm_agent/gmail_handler.py --auth {email}"
                )
            if not CLIENT_SECRET_PATH.exists():
                return None, email, f"Missing OAuth credentials file at: {CLIENT_SECRET_PATH}"

            flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET_PATH), SCOPES)
            creds = flow.run_local_server(
                port=0,
                prompt="select_account consent",
                login_hint=email,
            )
            service = build("gmail", "v1", credentials=creds, cache_discovery=False)
            profile = service.users().getProfile(userId="me").execute()
            actual_email = profile.get("emailAddress", "").lower()
            if actual_email and actual_email != email.lower():
                return None, email, (
                    f"Signed in as '{actual_email}', but expected '{email}'. "
                    f"Token was NOT saved. Please re-run and choose '{email}'."
                )
            token_file.write_text(creds.to_json(), encoding="utf-8")
            return service, email, None

        service = build("gmail", "v1", credentials=creds, cache_discovery=False)
        return service, email, None

    def authenticate(self, account: str) -> str:
        _, email, err = self._get_service(account, allow_interactive=True)
        if err:
            return f"Failed to authenticate {email}: {err}"
        return f"Authenticated Gmail account: {email}"

    def list_accounts(self) -> str:
        lines = []
        for email in KNOWN_ACCOUNTS:
            status = "authenticated" if _token_path(email).exists() else "not authenticated"
            default_tag = " (default)" if email == DEFAULT_ACCOUNT else ""
            lines.append(f"- {email}{default_tag}: {status}")
        return "Configured Gmail accounts:\n" + "\n".join(lines)

    def list_emails(self, account: Optional[str] = None, count: int = 5, query: str = "") -> str:
        service, email, err = self._get_service(account)
        if err:
            return err

        limit = max(1, min(20, int(count or 5)))
        try:
            params = {"userId": "me", "maxResults": limit}
            if query and query.strip():
                params["q"] = query.strip()
            results = service.users().messages().list(**params).execute()
            messages = results.get("messages", [])
            if not messages:
                return f"No emails found in {email}" + (f" matching '{query}'." if query else ".")

            lines = [f"Latest {len(messages)} email(s) for {email}:"]
            for idx, msg_ref in enumerate(messages, start=1):
                msg_id = msg_ref["id"]
                msg = service.users().messages().get(
                    userId="me",
                    id=msg_id,
                    format="metadata",
                    metadataHeaders=["From", "Subject", "Date"],
                ).execute()
                headers = msg.get("payload", {}).get("headers", [])
                sender = _header_value(headers, "From") or "Unknown sender"
                subject = _header_value(headers, "Subject") or "(No subject)"
                date = _header_value(headers, "Date") or "Unknown date"
                snippet = (msg.get("snippet") or "").strip()
                lines.append(
                    f"\n{idx}. [ID: {msg_id}]\n"
                    f"   From: {sender}\n"
                    f"   Subject: {subject}\n"
                    f"   Date: {date}\n"
                    f"   Snippet: {snippet}"
                )
            return "\n".join(lines)
        except Exception as e:
            return f"Failed to list emails for {email}: {e}"

    def read_email(self, message_id: str, account: Optional[str] = None) -> str:
        service, email, err = self._get_service(account)
        if err:
            return err
        if not message_id or not message_id.strip():
            return "Missing 'message_id' to read email."

        try:
            msg = service.users().messages().get(
                userId="me",
                id=message_id.strip(),
                format="full",
            ).execute()
            headers = msg.get("payload", {}).get("headers", [])
            sender = _header_value(headers, "From") or "Unknown sender"
            to = _header_value(headers, "To") or email
            subject = _header_value(headers, "Subject") or "(No subject)"
            date = _header_value(headers, "Date") or "Unknown date"
            body = _extract_body(msg.get("payload", {})) or (msg.get("snippet") or "(Empty body)")
            if len(body) > 4000:
                body = body[:4000] + "\n...[truncated]"
            return (
                f"Account: {email}\n"
                f"Message ID: {msg.get('id')}\n"
                f"Thread ID: {msg.get('threadId')}\n"
                f"From: {sender}\n"
                f"To: {to}\n"
                f"Subject: {subject}\n"
                f"Date: {date}\n\n"
                f"{body}"
            )
        except Exception as e:
            return f"Failed to read email '{message_id}' for {email}: {e}"

    def send_email(self, to: str, subject: str, body: str, account: Optional[str] = None) -> str:
        service, email, err = self._get_service(account)
        if err:
            return err
        if not to or not body:
            return "Both 'to' and 'body' are required to send an email."

        try:
            mime_msg = EmailMessage()
            mime_msg["To"] = to.strip()
            mime_msg["From"] = email
            mime_msg["Subject"] = (subject or "(No subject)").strip()
            mime_msg.set_content(body)

            encoded = base64.urlsafe_b64encode(mime_msg.as_bytes()).decode("utf-8")
            sent = service.users().messages().send(
                userId="me",
                body={"raw": encoded},
            ).execute()
            return f"Email sent from {email} to {to.strip()} (Message ID: {sent.get('id')})."
        except Exception as e:
            return f"Failed to send email from {email}: {e}"

    def reply_to_email(self, message_id: str, body: str, account: Optional[str] = None) -> str:
        service, email, err = self._get_service(account)
        if err:
            return err
        if not message_id or not body:
            return "Both 'message_id' and 'body' are required to reply to an email."

        try:
            orig = service.users().messages().get(
                userId="me",
                id=message_id.strip(),
                format="metadata",
                metadataHeaders=["From", "Reply-To", "Subject", "Message-ID", "References"],
            ).execute()
            headers = orig.get("payload", {}).get("headers", [])
            reply_to = _header_value(headers, "Reply-To") or _header_value(headers, "From")
            orig_subject = _header_value(headers, "Subject") or ""
            orig_msg_id = _header_value(headers, "Message-ID")
            orig_refs = _header_value(headers, "References")
            thread_id = orig.get("threadId")

            if not reply_to:
                return f"Could not determine recipient address for message '{message_id}'."

            subject = orig_subject if orig_subject.lower().startswith("re:") else f"Re: {orig_subject}"
            mime_msg = EmailMessage()
            mime_msg["To"] = reply_to
            mime_msg["From"] = email
            mime_msg["Subject"] = subject.strip()
            if orig_msg_id:
                mime_msg["In-Reply-To"] = orig_msg_id
                refs = f"{orig_refs} {orig_msg_id}".strip() if orig_refs else orig_msg_id
                mime_msg["References"] = refs
            mime_msg.set_content(body)

            encoded = base64.urlsafe_b64encode(mime_msg.as_bytes()).decode("utf-8")
            payload = {"raw": encoded}
            if thread_id:
                payload["threadId"] = thread_id

            sent = service.users().messages().send(userId="me", body=payload).execute()
            return (
                f"Reply sent from {email} to {reply_to} "
                f"(Subject: '{subject}', Message ID: {sent.get('id')})."
            )
        except Exception as e:
            return f"Failed to reply to email '{message_id}' from {email}: {e}"

    def execute_action(
        self,
        action: str,
        account: Optional[str] = None,
        count: int = 5,
        query: str = "",
        message_id: str = "",
        to: str = "",
        subject: str = "",
        body: str = "",
    ) -> str:
        act = (action or "").lower().strip()
        if act == "list_accounts":
            return self.list_accounts()
        if act == "list_emails":
            return self.list_emails(account=account, count=count, query=query)
        if act == "read_email":
            return self.read_email(message_id=message_id, account=account)
        if act == "send_email":
            return self.send_email(to=to, subject=subject, body=body, account=account)
        if act == "reply_email":
            return self.reply_to_email(message_id=message_id, body=body, account=account)
        return f"Unknown Gmail action: '{action}'."


def main():
    parser = argparse.ArgumentParser(description="Manage Gmail OAuth tokens for AI Overtake.")
    parser.add_argument("--auth", help="Authenticate an account email/alias, or 'all' for all 3 accounts.")
    parser.add_argument("--status", action="store_true", help="Show authentication status for all accounts.")
    args = parser.parse_args()

    handler = Gmail_Handler()
    if args.auth:
        targets = KNOWN_ACCOUNTS if args.auth.lower() == "all" else [args.auth]
        for target in targets:
            print(f"\n--- Authenticating: {resolve_account(target)} ---")
            print(handler.authenticate(target))
    else:
        print(handler.list_accounts())


if __name__ == "__main__":
    main()
