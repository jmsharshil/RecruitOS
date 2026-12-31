"""
accounts/email_utils.py

Org-aware email sending utilities with robust fallback.

- Encrypts/decrypts SMTP passwords using Fernet symmetric encryption.
- Builds per-org Django email backend instances dynamically.
- Renders templates with org branding injected (logo, colors, footer).
- **Enforces fallback to global SMTP credentials** (from .env / settings.EMAIL_*) 
  when OrganizationEmailConfig is missing, inactive, or fails at send-time 
  (e.g. SMTPAuthenticationError). This fixes set_pin email delivery failures.
"""
import base64
import logging
import smtplib
from django.conf import settings
from accounts.models import OrganizationEmailConfig, User
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from django.core.mail import EmailMultiAlternatives, get_connection
from django.core.mail.backends.smtp import EmailBackend as SMTPBackend
from django.template.loader import render_to_string
from django.template import Template, Context

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Encryption helpers (Fernet / cryptography library)
# Falls back to base64 obfuscation if cryptography is not installed so the
# app still runs during development without the extra dependency.
# ---------------------------------------------------------------------------

def _get_fernet():
    """Return a Fernet instance keyed from settings.EMAIL_ENCRYPTION_KEY."""
    try:
        from cryptography.fernet import Fernet
        key = getattr(settings, 'EMAIL_ENCRYPTION_KEY', None)
        if not key:
            # Auto-generate and warn — prod should always set this
            logger.warning(
                "EMAIL_ENCRYPTION_KEY not set in settings. "
                "SMTP passwords will use base64 obfuscation only."
            )
            return None
        if isinstance(key, str):
            key = key.encode()
        return Fernet(key)
    except ImportError:
        logger.warning("cryptography package not installed; SMTP passwords use base64 obfuscation.")
        return None


def encrypt_value(raw: str) -> str:
    """Encrypt a plaintext string. Returns a string safe to store in DB."""
    if not raw:
        return ''
    fernet = _get_fernet()
    if fernet:
        return fernet.encrypt(raw.encode()).decode()
    # Fallback: base64 (not secure, only for dev)
    return base64.b64encode(raw.encode()).decode()


def decrypt_value(encrypted: str) -> str:
    """Decrypt a previously encrypted string. Returns plaintext."""
    if not encrypted:
        return ''
    fernet = _get_fernet()
    try:
        if fernet:
            return fernet.decrypt(encrypted.encode()).decode()
        # Fallback: base64
        return base64.b64decode(encrypted.encode()).decode()
    except Exception as exc:
        logger.error(f"Failed to decrypt SMTP password: {exc}")
        return ''


# ---------------------------------------------------------------------------
# Email backend factory
# ---------------------------------------------------------------------------

def get_org_email_connection(organization):
    """
    Return a Django email backend for the organization.
    If no active OrganizationEmailConfig (or missing/invalid credentials), falls back
    to the default backend configured in settings.py (.env EMAIL_* vars).
    Note: SMTP auth failures are caught at send-time in send_org_email() for
    explicit global retry (see there for full fallback logic).
    """
    if not organization:
        return get_connection()

    try:
        cfg = organization.email_config
        if not cfg.is_active or not cfg.smtp_username or not cfg.get_smtp_password():
            raise AttributeError("inactive or unconfigured")
        # Prefer org config but fallback to settings.py values for missing fields
        return SMTPBackend(
            host=cfg.smtp_host or getattr(settings, 'EMAIL_HOST', 'smtp.gmail.com'),
            port=cfg.smtp_port or getattr(settings, 'EMAIL_PORT', 587),
            username=cfg.smtp_username,
            password=cfg.get_smtp_password(),
            use_tls=cfg.use_tls,
            use_ssl=cfg.use_ssl,
            fail_silently=False,
        )
    except Exception as exc:
        # No valid org config — use Django default from settings.py
        logger.info(
            f"No active/valid email config for org '{getattr(organization, 'name', 'N/A')}': {exc}. "
            f"Using default from settings.py (EMAIL_HOST={getattr(settings, 'EMAIL_HOST', 'N/A')})"
        )
        return get_connection()


def get_org_from_email(organization):
    """Return the 'From' address to use for this org's emails."""
    try:
        cfg = organization.email_config
        if cfg.is_active and cfg.from_email:
            name = cfg.from_name or organization.name
            return f"{name} <{cfg.from_email}>"
    except Exception:
        pass
    return settings.DEFAULT_FROM_EMAIL


# ---------------------------------------------------------------------------
# Branding / template helpers
# ---------------------------------------------------------------------------

def get_org_branding(organization, template_key: str) -> dict:
    """
    Return a dict of branding variables for the given org + template key.
    Always returns a valid dict (defaults if no org template configured).
    """
    defaults = {
        'org_name': organization.name if organization else 'RecruitOS',
        'org_logo': '',
        'primary_color': '#1e40af',
        'secondary_color': '#f8fafc',
        'footer_text': f'© {organization.name} — Powered by RecruitOS' if organization else '© RecruitOS',
        'custom_html': '',
    }
    if not organization:
        return defaults
    try:
        tmpl = organization.email_templates.filter(
            template_key=template_key, is_active=True
        ).first()
        if tmpl:
            return {
                'org_name': organization.name,
                'org_logo': tmpl.logo_url,
                'primary_color': tmpl.primary_color,
                'secondary_color': tmpl.secondary_color,
                'footer_text': tmpl.footer_text or defaults['footer_text'],
                'custom_html': tmpl.custom_html,
            }
    except Exception:
        pass
    return defaults


# ---------------------------------------------------------------------------
# Main send helper
# ---------------------------------------------------------------------------

def _enforce_calibri_12pt(html: str) -> str:
    """
    Force inline `font-family: Calibri; font-size: 12pt;` on all text/table HTML tags
    so email clients like Outlook (which ignore <style> inheritance and default to Aptos)
    render every element strictly in Calibri 12pt.
    """
    if not html or not isinstance(html, str):
        return html

    import re

    target_tags = ('body', 'div', 'p', 'table', 'th', 'td', 'span', 'a', 'li')
    tag_pattern = re.compile(
        r'<(?P<tag>' + '|'.join(target_tags) + r')(?P<attrs>\b[^>]*)>',
        re.IGNORECASE
    )
    style_pattern = re.compile(r'style\s*=\s*(?P<quote>["\'])(?P<val>.*?)(?P=quote)', re.IGNORECASE | re.DOTALL)

    calibri_css = (
        "font-family: 'Calibri', sans-serif; font-size: 12pt; "
        "mso-ascii-font-family: Calibri; mso-hansi-font-family: Calibri; mso-bidi-font-family: Calibri;"
    )

    def _inject(match):
        tag = match.group('tag')
        attrs = match.group('attrs') or ''
        style_match = style_pattern.search(attrs)
        if style_match:
            quote = style_match.group('quote')
            val = style_match.group('val')
            # Remove any existing font-family / font-size declarations
            val = re.sub(r'font-family\s*:[^;]*;?', '', val, flags=re.IGNORECASE)
            val = re.sub(r'font-size\s*:[^;]*;?', '', val, flags=re.IGNORECASE)
            val = re.sub(r'mso-(?:ascii|hansi|bidi)-font-family\s*:[^;]*;?', '', val, flags=re.IGNORECASE).strip()
            if val and not val.endswith(';'):
                val += ';'
            new_style = f'style={quote}{val} {calibri_css}{quote}'
            attrs = attrs[:style_match.start()] + new_style + attrs[style_match.end():]
        else:
            attrs = f' style="{calibri_css}"{attrs}'
        return f'<{tag}{attrs}>'

    html = tag_pattern.sub(_inject, html)

    # Also wrap inner content of <p>, <td>, <th> in an inline <span> with Calibri 12pt
    # so copying text from Outlook/Webmail and pasting into Microsoft Word/Outlook preserves Calibri 12pt
    # instead of falling back to Microsoft's default Aptos font.
    inner_wrap_pattern = re.compile(
        r'(<(?P<tag>p|td|th)\b[^>]*>)(?P<inner>.*?)(</(?P=tag)>)',
        re.IGNORECASE | re.DOTALL
    )

    def _wrap_inner(match):
        open_tag = match.group(1)
        inner = match.group('inner')
        close_tag = match.group(4)
        stripped = inner.strip()
        if not stripped or stripped.lower().startswith('<font face="calibri"'):
            return match.group(0)
        return f'{open_tag}<font face="Calibri" style="{calibri_css}"><span style="{calibri_css}">{inner}</span></font>{close_tag}'

    return inner_wrap_pattern.sub(_wrap_inner, html)


def render_org_email(organization, subject: str, template_name: str, context: dict):
    """
    Render an email template with org branding without sending it.
    Returns (subject, html_message, plain_message).
    """
    branding = get_org_branding(organization, template_name)
    context.update(branding)

    # Check for custom_html override first
    if branding.get('custom_html'):
        try:
            html_message = Template(branding['custom_html']).render(Context(context))
        except Exception as exc:
            logger.warning(f"Custom HTML render failed for {template_name}: {exc}")
            html_message = render_to_string(f'emails/{template_name}.html', context)
    else:
        html_message = render_to_string(f'emails/{template_name}.html', context)

    html_message = _enforce_calibri_12pt(html_message)
    plain_message = context.get('plain_message', subject)
    return subject, html_message, plain_message


def send_org_email(organization, subject: str, template_name: str, context: dict, recipient_list: list, from_email_override: str = None, attachments: list = None, cc_list: list = None, log_kwargs: dict = None, html_message_override: str = None):
    """
    Render an email template with org branding and send via the org's SMTP
    (or Django default if not configured). **Enforces fallback to global
    credentials from settings.py / .env on SMTP auth or connection failures.**
    This ensures set_pin emails (and others) always deliver when org config
    is broken (e.g. invalid Outlook/Gmail credentials).

    :param organization: Organization instance (may be None for system emails)
    :param subject: Email subject string
    :param template_name: Template key / file name (e.g. 'set_pin')
    :param context: Template context dict (branding vars are auto-injected)
    :param recipient_list: List of recipient email strings
    :param from_email_override: Optional email to use in the From header
    :param attachments: Optional list of tuples (filename, content, mimetype)
    """
    branding = get_org_branding(organization, template_name)
    context.update(branding)

    if html_message_override:
        html_message = _enforce_calibri_12pt(html_message_override)
        plain_message = context.get('plain_message', subject)
    else:
        _, html_message, plain_message = render_org_email(organization, subject, template_name, context)
    
    sender_user = None
    if from_email_override:
        try:
            sender_user = User.objects.get(email=from_email_override)
        except User.DoesNotExist:
            pass

    # --- Auto-generate in-app notifications for registered users ---
    try:
        from notifications.models import NotificationType
        from notifications.services import NotificationService
        
        target_roles = context.get('target_roles', [])
        
        if target_roles:
            users_to_notify = User.objects.filter(role__in=target_roles, is_active=True)
            if organization:
                users_to_notify = users_to_notify.filter(organization=organization)
        else:
            users_to_notify = User.objects.filter(email__in=recipient_list)
            if organization:
                users_to_notify = users_to_notify.filter(organization=organization)
            
        for u in users_to_notify:
            link = context.get('url', '')
            if link and link.startswith('http'):
                from urllib.parse import urlparse
                parsed = urlparse(link)
                link = parsed.path
                if parsed.query:
                    link = f"{link}?{parsed.query}"
            
            NotificationService.create_notification(
                user=u,
                from_user=sender_user,
                organization=organization,
                title=subject,
                message=plain_message,
                type=NotificationType.INFO,
                name=context.get('notification_name', context.get('name', '')),
                event=context.get('notification_event', context.get('event', '')),
                process=context.get('notification_process', context.get('process', '')),
                link=link
            )
    except Exception as e:
        logger.error(f"Failed to create in-app notifications in send_org_email: {e}")

    def _save_email_log(status='sent', error_msg=''):
        try:
            from notifications.models import EmailLog
            
            kwargs = log_kwargs or {}
            # Allow log_kwargs to override sender if provided
            final_sender = kwargs.pop('sender', sender_user)
            
            EmailLog.objects.create(
                organization=organization,
                sender=final_sender,
                recipient_email=recipient_list[0] if recipient_list else '',
                cc_emails=cc_list or [],
                subject=subject,
                body_html=html_message,
                email_type=template_name,
                status=status,
                error_message=error_msg,
                **kwargs
            )
        except Exception as e:
            logger.error(f"Failed to save EmailLog: {e}")


    
    if from_email_override:
        from_email = from_email_override
        
        # --- NEW: Check if the override user has Google API Tokens ---
        if sender_user and sender_user.google_access_token:
            logger.info(f"Attempting to send email via Gmail API for {from_email_override}")
            
            creds = Credentials(
                token=sender_user.google_access_token,
                refresh_token=sender_user.google_refresh_token,
                token_uri="https://oauth2.googleapis.com/token",
                client_id=getattr(settings, 'GOOGLE_OAUTH_CLIENT_ID', None),
                client_secret=getattr(settings, 'GOOGLE_OAUTH_CLIENT_SECRET', None),
            )
            service = build('gmail', 'v1', credentials=creds)
            
            # Fetch user's Gmail signature
            try:
                aliases = service.users().settings().sendAs().list(userId='me').execute()
                signature = ""
                # First try to find signature for the specific alias we're sending from
                for alias in aliases.get('sendAs', []):
                    if alias.get('sendAsEmail') == from_email_override:
                        signature = alias.get('signature', '')
                        break
                
                # Fallback to primary alias if not found or empty
                if not signature:
                    for alias in aliases.get('sendAs', []):
                        if alias.get('isPrimary'):
                            signature = alias.get('signature', '')
                            break
                
                if signature:
                    if '</div>' in html_message:
                        # Find the last closing div and insert before it
                        last_div_idx = html_message.rfind('</div>')
                        html_message = html_message[:last_div_idx] + f"<br><br>{signature}" + html_message[last_div_idx:]
                    elif '</body>' in html_message:
                        html_message = html_message.replace('</body>', f'<br><br>{signature}</body>')
                    else:
                        html_message += f"<br><br>{signature}"
                        
                    import re
                    plain_signature = re.sub('<[^<]+?>', '', signature)
                    plain_message += f"\n\n{plain_signature}"
            except Exception as e:
                logger.error(f"Failed to fetch Gmail signature: {e}")

            from email.message import EmailMessage
            import mimetypes
            
            message = EmailMessage()
            message['To'] = ", ".join(recipient_list)
            if cc_list:
                message['Cc'] = ", ".join(cc_list)
            message['From'] = from_email
            message['Subject'] = subject

            message.set_content(plain_message)
            message.add_alternative(html_message, subtype='html')
            
            if attachments:
                for filename, content, mimetype in attachments:
                    maintype, subtype = mimetype.split('/', 1)
                    if isinstance(content, str):
                        content = content.encode('utf-8')
                    message.add_attachment(content, maintype=maintype, subtype=subtype, filename=filename)

            raw_message = base64.urlsafe_b64encode(message.as_bytes()).decode('utf-8')
            
            try:
                sent_msg = service.users().messages().send(userId='me', body={'raw': raw_message}).execute()
                logger.info(f"Successfully sent via Gmail API! Message ID: {sent_msg['id']}")
                _save_email_log(status='sent')
                return  # Exit early, we sent it successfully via API
            except Exception as e:
                logger.error(f"Gmail API send failed: {e}. Falling back to standard SMTP.")
        elif sender_user and sender_user.microsoft_access_token:
            logger.info(f"Attempting to send email via Microsoft Graph API for {from_email_override}")
            try:
                import msal
                import requests as http_requests
                from django.utils import timezone
                
                access_token = sender_user.microsoft_access_token
                if not sender_user.microsoft_token_expiry or sender_user.microsoft_token_expiry <= timezone.now():
                    if sender_user.microsoft_refresh_token:
                        tenant = getattr(settings, 'MICROSOFT_OAUTH_TENANT_ID', 'common')
                        authority = f"https://login.microsoftonline.com/{tenant}"
                        msal_app = msal.ConfidentialClientApplication(
                            client_id=getattr(settings, 'MICROSOFT_OAUTH_CLIENT_ID', ''),
                            client_credential=getattr(settings, 'MICROSOFT_OAUTH_CLIENT_SECRET', ''),
                            authority=authority,
                        )
                        result = msal_app.acquire_token_by_refresh_token(
                            refresh_token=sender_user.microsoft_refresh_token,
                            scopes=['User.Read', 'Mail.Send', 'MailboxSettings.Read']
                        )
                        if "access_token" in result:
                            access_token = result["access_token"]
                            sender_user.microsoft_access_token = access_token
                            if "refresh_token" in result:
                                sender_user.microsoft_refresh_token = result["refresh_token"]
                            if "expires_in" in result:
                                from datetime import timedelta
                                sender_user.microsoft_token_expiry = timezone.now() + timedelta(seconds=int(result["expires_in"]))
                            sender_user.save(update_fields=['microsoft_access_token', 'microsoft_refresh_token', 'microsoft_token_expiry'])
                        else:
                            logger.error(f"Microsoft token refresh failed: {result.get('error_description')}")
                            raise Exception("Failed to refresh Microsoft token")
                    else:
                        raise Exception("Microsoft token expired and no refresh token available")
                
                signature = ""
                try:
                    sig_resp = http_requests.get(
                        "https://graph.microsoft.com/v1.0/me/mailboxSettings/signature",
                        headers={"Authorization": f"Bearer {access_token}"},
                        timeout=5
                    )
                    if sig_resp.status_code == 200:
                        sig_data = sig_resp.json()
                        # We usually want the HTML version if available, graph API returns HTML usually.
                        signature = sig_data.get('value', '') 
                except Exception as e:
                    logger.error(f"Failed to fetch Microsoft signature: {e}")
                    
                if signature:
                    if '</div>' in html_message:
                        last_div_idx = html_message.rfind('</div>')
                        html_message = html_message[:last_div_idx] + f"<br><br>{signature}" + html_message[last_div_idx:]
                    elif '</body>' in html_message:
                        html_message = html_message.replace('</body>', f'<br><br>{signature}</body>')
                    else:
                        html_message += f"<br><br>{signature}"
                        
                    import re
                    plain_signature = re.sub('<[^<]+?>', '', signature)
                    plain_message += f"\n\n{plain_signature}"
                    
                mail_body = {
                    "message": {
                        "subject": subject,
                        "body": {
                            "contentType": "HTML",
                            "content": html_message
                        },
                        "from": {
                            "emailAddress": {
                                "address": from_email,
                                "name": sender_user.name if sender_user else ""
                            }
                        },
                        "toRecipients": [{"emailAddress": {"address": email}} for email in recipient_list],
                        "ccRecipients": [{"emailAddress": {"address": email}} for email in (cc_list or [])],
                        "attachments": []
                    },
                    "saveToSentItems": True
                }
                
                if attachments:
                    for filename, content, mimetype in attachments:
                        if isinstance(content, str):
                            content = content.encode('utf-8')
                        encoded_content = base64.b64encode(content).decode('utf-8')
                        mail_body["message"]["attachments"].append({
                            "@odata.type": "#microsoft.graph.fileAttachment",
                            "name": filename,
                            "contentType": mimetype,
                            "contentBytes": encoded_content
                        })
                        
                send_resp = http_requests.post(
                    "https://graph.microsoft.com/v1.0/me/sendMail",
                    headers={
                        "Authorization": f"Bearer {access_token}",
                        "Content-Type": "application/json"
                    },
                    json=mail_body,
                    timeout=10
                )
                
                if send_resp.status_code in [200, 202]:
                    logger.info("Successfully sent via Microsoft Graph API!")
                    _save_email_log(status='sent')
                    return
                else:
                    logger.error(f"Microsoft Graph API send failed: {send_resp.text}")
                    raise Exception(f"Graph API Error: {send_resp.status_code}")
                    
            except Exception as e:
                logger.error(f"Microsoft Graph API email process failed: {e}. Falling back to standard SMTP.")
    else:
        from_email = get_org_from_email(organization)

    # Try org-specific connection first (may raise SMTP auth errors at send time)
    connection = get_org_email_connection(organization)

    try:
        from email.utils import make_msgid
        
        # Prevent spoofing rejection by using the authorized sender for SMTP
        actual_from_email = get_org_from_email(organization)
        reply_to = [from_email_override] if from_email_override else None
        
        msg = EmailMultiAlternatives(
            subject=subject,
            body=plain_message,
            from_email=actual_from_email,
            to=recipient_list,
            cc=cc_list,
            reply_to=reply_to,
            connection=connection,
            headers={'Message-ID': make_msgid(domain='recruitos.jmstech.co')}
        )
        msg.attach_alternative(html_message, 'text/html')
        
        if attachments:
            for filename, content, mimetype in attachments:
                msg.attach(filename, content, mimetype)
                
        import time
        try:
            msg.send()
        except Exception as org_retry_exc:
            logger.warning(f"Org SMTP send failed initially: {org_retry_exc}. Retrying in 5s...")
            try:
                msg.connection.close()
            except Exception: pass
            time.sleep(5)
            msg.connection = get_org_email_connection(organization)
            msg.send()
            
        print(f"==========> [DEBUG] Org SMTP send SUCCESS to {recipient_list}")
        logger.info(
            f"Email '{template_name}' sent to {recipient_list} "
            f"via org={getattr(organization, 'name', 'default')}"
        )
        _save_email_log(status='sent')
        return
    except (smtplib.SMTPAuthenticationError, smtplib.SMTPException, OSError) as exc:
        print(f"==========> [DEBUG] Org SMTP FAILED (Auth/Connection): {exc}")
        logger.warning(
            f"Org SMTP failed for '{template_name}' to {recipient_list} "
            f"(org={getattr(organization, 'name', 'N/A')}): {exc}. "
            "Falling back to global credentials from .env/settings."
        )
    except Exception as exc:
        logger.error(f"Unexpected error preparing email '{template_name}': {exc}")
        raise

    # === GLOBAL FALLBACK ===
    try:
        from email.utils import make_msgid
        global_conn = get_connection(fail_silently=False)
        reply_to = [from_email_override] if from_email_override else None
        
        msg_fallback = EmailMultiAlternatives(
            subject=subject,
            body=plain_message,
            from_email=getattr(settings, 'EMAIL_HOST_USER', settings.DEFAULT_FROM_EMAIL),
            to=recipient_list,
            cc=cc_list,
            reply_to=reply_to,
            connection=global_conn,
            headers={'Message-ID': make_msgid(domain='recruitos.jmstech.co')}
        )
        msg_fallback.attach_alternative(html_message, 'text/html')
        
        if attachments:
            for filename, content, mimetype in attachments:
                msg_fallback.attach(filename, content, mimetype)
                
        import time
        try:
            msg_fallback.send()
        except Exception as retry_exc:
            logger.warning(f"Fallback send failed: {retry_exc}. Retrying in 5s...")
            try:
                msg_fallback.connection.close()
            except Exception: pass
            time.sleep(5)
            msg_fallback.connection = get_connection(fail_silently=False)
            msg_fallback.send()
            
        print(f"==========> [DEBUG] Global Fallback SMTP send SUCCESS to {recipient_list}")
        logger.info(
            f"Email '{template_name}' sent to {recipient_list} "
            f"via GLOBAL fallback credentials (settings.EMAIL_*)"
        )
        _save_email_log(status='sent')
    except Exception as fallback_exc:
        print(f"==========> [DEBUG] Global Fallback SMTP FAILED: {fallback_exc}")
        logger.error(
            f"Global fallback ALSO failed for '{template_name}' to {recipient_list}: {fallback_exc}"
        )
        _save_email_log(status='failed', error_msg=str(fallback_exc))
        raise
