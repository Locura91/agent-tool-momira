"""
Simple SMTP mailer used for registration confirmations.

Environment variables (set in Render dashboard):
  SMTP_HOST     e.g. smtp.gmail.com or mail.your-host.de
  SMTP_PORT     465 (SSL) or 587 (STARTTLS) — default 587
  SMTP_USER     sender address / login
  SMTP_PASS     password / app-password
  SMTP_FROM     display name + address, e.g. "Travel Agent Kit <noreply@momira.de>"
                defaults to SMTP_USER if not set
  CC_EMAIL      always-CC address, default info@momira.de
"""

from __future__ import annotations

import os
import smtplib
import ssl
from email.message import EmailMessage

try:
    import requests as _requests
except ImportError:
    _requests = None  # type: ignore


MOMIRA_GOOGLE = "https://g.page/r/CeqHXc2-NckXEBM/review"


def _cfg(key: str, default: str = "") -> str:
    return os.environ.get(key, default).strip()


def _resend_send(subject: str, from_addr: str, to_email: str, html_body: str,
                 text_body: str, cc: str | None = None) -> None:
    payload: dict = {
        "from": from_addr,
        "to": [to_email],
        "subject": subject,
        "html": html_body,
        "text": text_body,
    }
    if cc:
        payload["cc"] = [cc]
    res = _requests.post(
        "https://api.resend.com/emails",
        headers={"Authorization": f"Bearer {_cfg('RESEND_API_KEY')}",
                 "Content-Type": "application/json"},
        json=payload,
        timeout=20,
    )
    if res.status_code >= 400:
        try:
            err = res.json()
            raise RuntimeError(err.get("message") or str(err))
        except ValueError:
            raise RuntimeError(f"Resend HTTP {res.status_code}: {res.text[:200]}")


def send_plain_email(*, to_email: str, subject: str, body: str) -> None:
    host = _cfg("SMTP_HOST")
    port = int(_cfg("SMTP_PORT", "587"))
    user = _cfg("SMTP_USER")
    password = _cfg("SMTP_PASS")
    from_addr = _cfg("SMTP_FROM") or user
    if not host or not user or not password:
        print("[mailer] SMTP not configured — email skipped")
        return
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to_email
    msg.set_content(body)
    _smtp_send(msg)


def send_registration_email(
    *,
    to_email: str,
    agency_name: str,
    package_id: str,
    package_title: str,
    first_name: str,
    last_name: str,
    consumer_email: str,
    phone: str,
    nationality: str,
    passengers: list | None = None,
    address: str = "",
) -> None:
    """
    Send one registration notification email.
    - to_email  : the agency's email address
    - CC always goes to CC_EMAIL (default info@momira.de)
    Raises on SMTP failure so the caller can surface the error.
    """
    host = _cfg("SMTP_HOST")
    port = int(_cfg("SMTP_PORT", "587"))
    user = _cfg("SMTP_USER")
    password = _cfg("SMTP_PASS")
    from_addr = _cfg("SMTP_FROM") or user
    cc_addr = _cfg("CC_EMAIL", "info@momira.de")

    if not host or not user or not password:
        # SMTP not configured — log and skip (so the submission still saves to DB)
        print("[mailer] SMTP not configured — email skipped")
        return

    # Build passenger section
    pax_lines = ""
    if passengers:
        adults = [p for p in passengers if p.get("type") == "adult"]
        children = [p for p in passengers if p.get("type") == "child"]
        pax_lines = "\nPassengers\n──────────\n"
        for i, p in enumerate(adults, 1):
            pax_lines += f"Adult {i}:     {p.get('full_name', '—')}  (DOB: {p.get('dob', '—')})\n"
        for i, p in enumerate(children, 1):
            pax_lines += f"Child {i}:     {p.get('full_name', '—')}  (DOB: {p.get('dob', '—')})\n"

    # Use first passenger name if available, else the split first/last
    display_name = passengers[0].get("full_name", f"{first_name} {last_name}") if passengers else f"{first_name} {last_name}"
    subject = f"New Registration: {package_title or package_id} — {display_name}"

    body = f"""\
New travel registration received via Travel Agent Kit.

Package:     {package_title or '—'} (ID: {package_id})
Agency:      {agency_name}

Contact details
───────────────
E-mail:      {consumer_email}
Phone:       {phone or '—'}
Address:     {address or '—'}
Nationality: {nationality or '—'}
{pax_lines}
This registration was submitted through your shareable booking link.
"""

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to_email
    msg["Cc"] = cc_addr
    msg.set_content(body)

    _smtp_send(msg)


def send_registration_confirmation(
    *,
    to_email: str,
    first_name: str,
    package_title: str,
    agency_name: str,
    agency_email: str,
) -> None:
    """
    Confirmation email sent to the traveller after they submit a registration.
    Best-effort — failure is logged but does not affect the DB record.
    """
    has_resend = bool(_cfg("RESEND_API_KEY") and _requests is not None)
    has_smtp   = bool(_cfg("SMTP_HOST") and _cfg("SMTP_USER") and _cfg("SMTP_PASS"))
    if not has_resend and not has_smtp:
        print("[mailer] No email provider configured — confirmation email skipped")
        return

    from_addr = _cfg("SMTP_FROM") or _cfg("EMAIL_FROM") or _cfg("SMTP_USER") or "noreply@momira.travel"
    subject   = f"Your reservation request — {package_title}"

    html_body = f"""\
<!DOCTYPE html><html><body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;color:#111827;max-width:560px;margin:0 auto;padding:24px;">
<p>Dear {first_name},</p>
<p>Thank you for submitting your reservation request for <strong>{package_title}</strong>.</p>
<p>Your travel agent at <strong>{agency_name}</strong> has received your details and will be in touch shortly to confirm your booking.</p>
<p>If you have any questions in the meantime, feel free to reply to this email or contact us at <a href="mailto:{agency_email}" style="color:#17a39b;">{agency_email}</a>.</p>
<p style="margin-top:1.5rem">We look forward to making your journey unforgettable!<br><strong>The {agency_name} Team</strong></p>
<hr style="border:none;border-top:1px solid #e5e7eb;margin:2rem 0">
<p style="font-size:.75rem;color:#9ca3af">This is an automated confirmation. Your request is not yet a confirmed booking.</p>
</body></html>"""

    text_body = f"""\
Dear {first_name},

Thank you for submitting your reservation request for {package_title}.

Your travel agent at {agency_name} has received your details and will be in touch shortly to confirm your booking.

If you have any questions, contact us at {agency_email}.

We look forward to making your journey unforgettable!
The {agency_name} Team

---
This is an automated confirmation. Your request is not yet a confirmed booking.
"""
    _send(subject=subject, to_email=to_email, html_body=html_body,
          text_body=text_body, from_addr=from_addr)


def send_feedback_email(
    *,
    to_email: str,
    first_name: str,
    package_title: str,
    agency_name: str,
    agency_google_url: str | None,
    agency_tripadvisor_url: str | None,
    platforms: list[str],   # ["google", "tripadvisor"]
    lang: str = "en",       # "en" or "de"
    agent_email: str | None = None,
) -> None:
    """Send the post-trip feedback request to the customer (HTML email)."""
    has_resend = bool(_cfg("RESEND_API_KEY") and _requests is not None)
    has_smtp = bool(_cfg("SMTP_HOST") and _cfg("SMTP_USER") and _cfg("SMTP_PASS"))
    from_addr = _cfg("EMAIL_FROM") or _cfg("SMTP_FROM") or _cfg("SMTP_USER") or "info@momira.de"

    if not has_resend and not has_smtp:
        print("[mailer] No email provider configured — feedback email skipped")
        return


    btn_style = (
        "display:inline-block;margin:6px 0;padding:12px 24px;"
        "background:#17a39b;color:#ffffff;text-decoration:none;"
        "border-radius:8px;font-size:15px;font-weight:600;"
    )
    review_buttons_html = ""
    review_lines_text = []

    if lang == "de":
        subject = f"Wie war deine Reise, {first_name}? Wir freuen uns über dein Feedback!"
        if "google" in platforms and agency_google_url:
            review_buttons_html += f'<a href="{agency_google_url}" style="{btn_style}">★ {agency_name} auf Google bewerten</a><br>'
            review_lines_text.append(f"★ {agency_name} auf Google bewerten: {agency_google_url}")
        if "tripadvisor" in platforms and agency_tripadvisor_url:
            review_buttons_html += f'<a href="{agency_tripadvisor_url}" style="{btn_style}">★ {agency_name} auf TripAdvisor bewerten</a><br>'
            review_lines_text.append(f"★ {agency_name} auf TripAdvisor bewerten: {agency_tripadvisor_url}")
        review_buttons_html += f'<a href="{MOMIRA_GOOGLE}" style="{btn_style}">★ Momira Travel auf Google bewerten</a><br>'
        review_lines_text.append(f"★ Momira Travel auf Google bewerten: {MOMIRA_GOOGLE}")
        pkg_phrase = f"deiner {package_title} " if package_title else "deiner "
        html_body = f"""\
<!DOCTYPE html><html><body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;color:#111827;max-width:560px;margin:0 auto;padding:24px;">
<p>Liebe/r {first_name},</p>
<p>wir hoffen, du hattest eine tolle {pkg_phrase}Reise! Falls du kurz eine Bewertung hinterlassen magst, würden wir uns sehr freuen — das hilft anderen Reisenden und unterstützt unser Team.</p>
<div style="margin:20px 0;">{review_buttons_html}</div>
<p>Danke fürs Vertrauen — wir freuen uns auf dein nächstes Abenteuer!<br>Bei Fragen erreichst du uns unter <a href="mailto:info@momira.de" style="color:#17a39b;">info@momira.de</a>.</p>
<p>Herzliche Grüße,<br><strong>Dein Momira Travel Team</strong></p>
</body></html>"""
        text_body = f"""\
Liebe/r {first_name},

wir hoffen, du hattest eine tolle {pkg_phrase}Reise! Falls du kurz eine Bewertung hinterlassen magst, würden wir uns sehr freuen.

{chr(10).join(review_lines_text)}

Danke fürs Vertrauen! Bei Fragen erreichst du uns unter info@momira.de.

Herzliche Grüße,
Dein Momira Travel Team
"""
    else:
        subject = f"How was your trip, {first_name}? We'd love your feedback!"
        if "google" in platforms and agency_google_url:
            review_buttons_html += f'<a href="{agency_google_url}" style="{btn_style}">★ Review {agency_name} on Google</a><br>'
            review_lines_text.append(f"★ Review {agency_name} on Google: {agency_google_url}")
        if "tripadvisor" in platforms and agency_tripadvisor_url:
            review_buttons_html += f'<a href="{agency_tripadvisor_url}" style="{btn_style}">★ Review {agency_name} on TripAdvisor</a><br>'
            review_lines_text.append(f"★ Review {agency_name} on TripAdvisor: {agency_tripadvisor_url}")
        review_buttons_html += f'<a href="{MOMIRA_GOOGLE}" style="{btn_style}">★ Review Momira Travel on Google</a><br>'
        review_lines_text.append(f"★ Review Momira Travel on Google: {MOMIRA_GOOGLE}")
        pkg_phrase = f"your {package_title} " if package_title else ""
        thanks = f"Thank you for choosing <strong>{agency_name}</strong>." if agency_name == "Momira Travel" else f"Thank you for choosing <strong>{agency_name}</strong> and Momira Travel."
        thanks_text = f"Thank you for choosing {agency_name}." if agency_name == "Momira Travel" else f"Thank you for choosing {agency_name} and Momira Travel."
        html_body = f"""\
<!DOCTYPE html><html><body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;color:#111827;max-width:560px;margin:0 auto;padding:24px;">
<p>Dear {first_name},</p>
<p>We hope you had a wonderful time on {pkg_phrase}your holiday! If you have a moment, we'd love to hear your feedback — it helps other travellers and supports our team.</p>
<div style="margin:20px 0;">{review_buttons_html}</div>
<p>{thanks} For any future requests, feel free to contact us at <a href="mailto:info@momira.de" style="color:#17a39b;">info@momira.de</a>.</p>
<p>Warm regards,<br><strong>Your Momira Travel Team</strong></p>
</body></html>"""
        text_body = f"""\
Dear {first_name},

We hope you had a wonderful time on {pkg_phrase}your holiday! If you have a moment, we'd love to hear your feedback — it helps other travellers and supports our team.

{chr(10).join(review_lines_text)}

{thanks_text} For any future requests, feel free to contact us at info@momira.de.

Warm regards,
Your Momira Travel Team
"""

    cc = agent_email or "info@momira.de"
    _send(subject=subject, to_email=to_email, html_body=html_body,
          text_body=text_body, from_addr=from_addr, cc=cc)


def send_agency_registration_notification(
    *,
    agency_name: str,
    contact_person: str,
    email: str,
    street: str,
    city: str,
    country: str,
    whatsapp_number: str = "",
    tax_number: str = "",
    vat_id: str = "",
    billing_email: str = "",
    has_document: bool = False,
    registration_id: str = "",
) -> None:
    """Notify info@momira.de about a new agency registration."""
    to_addr = "info@momira.de"
    from_addr = _cfg("SMTP_FROM") or _cfg("EMAIL_FROM") or _cfg("SMTP_USER") or "noreply@momira.travel"
    subject = f"New Agency Registration: {agency_name} — {contact_person}"

    html_body = f"""\
<!DOCTYPE html><html><body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;color:#111827;max-width:600px;margin:0 auto;padding:24px;">
<h2 style="color:#17a39b;margin-bottom:4px;">New Agency Registration</h2>
<p style="color:#6b7280;margin-top:0;">A new agency has submitted a registration request.</p>
<table style="width:100%;border-collapse:collapse;margin:16px 0;">
<tr><td style="padding:6px 12px;font-weight:600;color:#374151;border-bottom:1px solid #e5e7eb;">Agency Name</td><td style="padding:6px 12px;border-bottom:1px solid #e5e7eb;">{agency_name}</td></tr>
<tr><td style="padding:6px 12px;font-weight:600;color:#374151;border-bottom:1px solid #e5e7eb;">Contact Person</td><td style="padding:6px 12px;border-bottom:1px solid #e5e7eb;">{contact_person}</td></tr>
<tr><td style="padding:6px 12px;font-weight:600;color:#374151;border-bottom:1px solid #e5e7eb;">Email</td><td style="padding:6px 12px;border-bottom:1px solid #e5e7eb;"><a href="mailto:{email}">{email}</a></td></tr>
<tr><td style="padding:6px 12px;font-weight:600;color:#374151;border-bottom:1px solid #e5e7eb;">Address</td><td style="padding:6px 12px;border-bottom:1px solid #e5e7eb;">{street}, {city}, {country}</td></tr>
<tr><td style="padding:6px 12px;font-weight:600;color:#374151;border-bottom:1px solid #e5e7eb;">WhatsApp</td><td style="padding:6px 12px;border-bottom:1px solid #e5e7eb;">{whatsapp_number or '—'}</td></tr>
<tr><td style="padding:6px 12px;font-weight:600;color:#374151;border-bottom:1px solid #e5e7eb;">Tax Number</td><td style="padding:6px 12px;border-bottom:1px solid #e5e7eb;">{tax_number or '—'}</td></tr>
<tr><td style="padding:6px 12px;font-weight:600;color:#374151;border-bottom:1px solid #e5e7eb;">VAT ID</td><td style="padding:6px 12px;border-bottom:1px solid #e5e7eb;">{vat_id or '—'}</td></tr>
<tr><td style="padding:6px 12px;font-weight:600;color:#374151;border-bottom:1px solid #e5e7eb;">Billing Email</td><td style="padding:6px 12px;border-bottom:1px solid #e5e7eb;">{billing_email or '—'}</td></tr>
<tr><td style="padding:6px 12px;font-weight:600;color:#374151;">Commercial Register</td><td style="padding:6px 12px;">{'Uploaded' if has_document else 'Not provided'}</td></tr>
</table>
<p style="margin-top:16px;">Review this registration in the <a href="https://agent.momira.travel/admin" style="color:#17a39b;font-weight:600;">Admin Dashboard</a>.</p>
</body></html>"""

    text_body = f"""\
New Agency Registration
=======================
Agency Name:      {agency_name}
Contact Person:   {contact_person}
Email:            {email}
Address:          {street}, {city}, {country}
WhatsApp:         {whatsapp_number or '—'}
Tax Number:       {tax_number or '—'}
VAT ID:           {vat_id or '—'}
Billing Email:    {billing_email or '—'}
Commercial Register: {'Uploaded' if has_document else 'Not provided'}

Review this registration in the Admin Dashboard:
https://agent.momira.travel/admin
"""
    _send(subject=subject, to_email=to_addr, html_body=html_body,
          text_body=text_body, from_addr=from_addr)


def send_agency_credentials_email(
    *,
    to_email: str,
    agency_name: str,
    contact_person: str,
    login_email: str,
    password: str,
) -> None:
    """Send login credentials to the newly approved agency."""
    from_addr = _cfg("SMTP_FROM") or _cfg("EMAIL_FROM") or _cfg("SMTP_USER") or "noreply@momira.travel"
    subject = f"Welcome to Momira Travel Agent Kit — {agency_name}"

    html_body = f"""\
<!DOCTYPE html><html><body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;color:#111827;max-width:560px;margin:0 auto;padding:24px;">
<h2 style="color:#17a39b;">Welcome to the Momira Travel Agent Kit!</h2>
<p>Dear {contact_person},</p>
<p>Your agency <strong>{agency_name}</strong> has been approved. You can now log in and start using our tools.</p>
<div style="background:#f0fdf4;border:1px solid #bbf7d0;border-radius:12px;padding:20px;margin:20px 0;">
<p style="margin:0 0 8px;font-weight:700;">Your login credentials:</p>
<p style="margin:0;">Email: <strong>{login_email}</strong></p>
<p style="margin:0;">Password: <strong>{password}</strong></p>
</div>
<p><a href="https://agent.momira.travel" style="display:inline-block;padding:12px 24px;background:#17a39b;color:#fff;text-decoration:none;border-radius:8px;font-weight:700;">Log in now</a></p>
<p style="margin-top:16px;color:#6b7280;font-size:.85rem;">Please change your password after your first login. If you have any questions, contact us at <a href="mailto:info@momira.de" style="color:#17a39b;">info@momira.de</a>.</p>
</body></html>"""

    text_body = f"""\
Welcome to the Momira Travel Agent Kit!

Dear {contact_person},

Your agency {agency_name} has been approved.

Your login credentials:
  Email:    {login_email}
  Password: {password}

Log in at: https://agent.momira.travel

Please change your password after your first login.
Contact: info@momira.de
"""
    _send(subject=subject, to_email=to_email, html_body=html_body,
          text_body=text_body, from_addr=from_addr)


def _smtp_send(msg: EmailMessage) -> None:
    host = _cfg("SMTP_HOST")
    port = int(_cfg("SMTP_PORT", "587"))
    user = _cfg("SMTP_USER")
    password = _cfg("SMTP_PASS")
    ctx = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=15) as s:
            s.login(user, password)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=15) as s:
            s.ehlo()
            s.starttls(context=ctx)
            s.login(user, password)
            s.send_message(msg)


def _send(*, subject: str, to_email: str, html_body: str, text_body: str,
          from_addr: str, cc: str | None = None) -> None:
    """Send via Resend if configured, otherwise SMTP."""
    if _cfg("RESEND_API_KEY") and _requests is not None:
        _resend_send(subject, from_addr, to_email, html_body, text_body, cc)
        return
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to_email
    if cc:
        msg["Cc"] = cc
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")
    _smtp_send(msg)
