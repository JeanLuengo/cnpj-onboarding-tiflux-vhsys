from __future__ import annotations

import smtplib
from email.mime.application import MIMEApplication
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from src.config import Settings


def _smtp_send(settings: Settings, msg: MIMEMultipart, recipients: list[str]) -> None:
    if not settings.smtp_host or not settings.smtp_user:
        raise RuntimeError("SMTP não configurado (SMTP_HOST / SMTP_USER).")
    if not recipients:
        raise RuntimeError("Nenhum destinatário de e-mail.")

    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=30) as server:
        if settings.smtp_use_tls:
            server.starttls()
        if settings.smtp_password:
            server.login(settings.smtp_user, settings.smtp_password)
        server.sendmail(msg["From"], recipients, msg.as_string())


def send_password_reset_email(
    settings: Settings,
    *,
    to_email: str,
    reset_url: str,
    user_name: str,
) -> None:
    subject = "CNPJ Onboarding — redefinição de senha"
    text_body = (
        f"Olá, {user_name}.\n\n"
        "Recebemos uma solicitação para redefinir sua senha no CNPJ Onboarding.\n"
        f"Acesse o link abaixo (válido por {settings.password_reset_token_hours} hora(s)):\n\n"
        f"{reset_url}\n\n"
        "Se você não solicitou esta alteração, ignore este e-mail.\n\n"
        "— CNPJ Onboarding"
    )
    html_body = f"""
    <p>Olá, <strong>{user_name}</strong>.</p>
    <p>Recebemos uma solicitação para redefinir sua senha no <strong>CNPJ Onboarding</strong>.</p>
    <p><a href="{reset_url}">Clique aqui para definir uma nova senha</a></p>
    <p>O link expira em {settings.password_reset_token_hours} hora(s).</p>
    <p>Se você não solicitou esta alteração, ignore este e-mail.</p>
  """

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = settings.smtp_from or settings.smtp_user
    msg["To"] = to_email
    msg.attach(MIMEText(text_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    _smtp_send(settings, msg, [to_email])


def send_debug_report_email(
    settings: Settings,
    *,
    to: list[str],
    subject: str,
    html_body: str,
    reply_to: str | None,
    screenshot_png: bytes,
    session_log_json: bytes,
) -> None:
    from_addr = settings.smtp_from or settings.smtp_user
    msg = MIMEMultipart("mixed")
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = ", ".join(to)
    if reply_to:
        msg["Reply-To"] = reply_to

    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText("Relatório de debug em anexo (HTML).", "plain", "utf-8"))
    alt.attach(MIMEText(html_body, "html", "utf-8"))
    msg.attach(alt)

    screenshot = MIMEImage(screenshot_png, _subtype="png")
    screenshot.add_header("Content-Disposition", "attachment", filename="screenshot.png")
    msg.attach(screenshot)

    log_part = MIMEApplication(session_log_json, _subtype="json")
    log_part.add_header("Content-Disposition", "attachment", filename="session-log.json")
    msg.attach(log_part)

    _smtp_send(settings, msg, to)
