import asyncio
import re
import smtplib
import ssl
from concurrent.futures import ThreadPoolExecutor
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import TYPE_CHECKING, Any, Literal, Union

import aiocache
import httpx
import jinja2
from pydantic import BaseModel, Field

from ayon_server.config import ayonconfig
from ayon_server.config.serverconfig import get_server_config
from ayon_server.exceptions import AyonException
from ayon_server.helpers.cloud import CloudUtils
from ayon_server.helpers.email_text import html_to_text
from ayon_server.logging import log_traceback, logger

if TYPE_CHECKING:
    from ayon_server.entities import UserEntity

MailingEnabled = Literal[False, "smtp", "api"]


@aiocache.cached()
async def is_mailing_enabled() -> MailingEnabled:
    """Check if mailing is enabled"""

    if ayonconfig.email_smtp_host:
        logger.debug("Enabled SMTP email support")
        return "smtp"

    try:
        headers = await CloudUtils.get_api_headers()
    except AyonException:
        return False

    try:
        async with httpx.AsyncClient(timeout=ayonconfig.http_timeout) as client:
            res = await client.get(
                f"{ayonconfig.ynput_cloud_api_url}/api/v1/me",
                headers=headers,
            )
    except (httpx.ConnectError, httpx.TimeoutException):
        return False

    try:
        res.raise_for_status()
    except httpx.HTTPStatusError:
        return False

    data = res.json()
    if data.get("subscriptions"):
        logger.debug("Enabled Ynput Cloud API email support")
        return "api"

    return False


class EmailRecipient(BaseModel):
    email: str = Field(..., examples=["john.doe@example.com"])
    name: str = Field(..., examples=["John Doe"])


def build_body(
    text: str | None = None,
    html: str | None = None,
) -> MIMEMultipart | MIMEText:
    body: MIMEMultipart | MIMEText
    if html:
        body = MIMEMultipart("alternative")
        if text:
            body.attach(MIMEText(text, "plain"))
        else:
            body.attach(
                MIMEText("No plain text version of the message is available", "plain")
            )
        body.attach(MIMEText(html, "html"))
    else:
        assert text is not None, "No text or html version of the message is available"
        body = MIMEText(text, "plain")
    return body


def send_smtp_email(
    recipients: list[str],
    subject: str,
    text: str | None = None,
    html: str | None = None,
) -> None:
    assert ayonconfig.email_smtp_host is not None, "SMTP server is not configured"
    assert ayonconfig.email_smtp_port is not None, "SMTP server is not configured"
    user = ayonconfig.email_smtp_user
    password = ayonconfig.email_smtp_pass

    if user:
        assert password is not None, "SMTP server password is not configured"

    message = build_body(text, html)
    message["Subject"] = subject
    message["From"] = ayonconfig.email_from
    message["To"] = ", ".join(recipients)

    with smtplib.SMTP(
        ayonconfig.email_smtp_host, ayonconfig.email_smtp_port, timeout=20
    ) as smtp:
        if ayonconfig.email_smtp_tls:
            context = ssl.create_default_context()
            smtp.starttls(context=context)

        if user and password:
            smtp.login(user, password)

        smtp.sendmail(ayonconfig.email_from, recipients, message.as_string())


async def send_api_email(
    recipients: list[str],
    subject: str,
    text: str | None = None,
    html: str | None = None,
) -> None:
    headers = await CloudUtils.get_api_headers()

    payload = {
        "recipients": recipients,
        "subject": subject,
        "text": text,
        "html": html,
    }

    url = f"{ayonconfig.ynput_cloud_api_url}/api/v1/sendmail"
    async with httpx.AsyncClient() as client:
        response = await client.post(url, json=payload, headers=headers)

    try:
        response.raise_for_status()
    except Exception as e:
        log_traceback()
        raise AyonException("Error while sending email via API") from e


async def send_mail(
    recipients: list[Union[str, EmailRecipient, "UserEntity"]],
    subject: str,
    text: str | None = None,
    html: str | None = None,
    *,
    raise_on_error: bool = False,
) -> None:
    mailing_enabled = await is_mailing_enabled()
    if not mailing_enabled:
        raise AyonException("Email is not configured")

    if html and not text:
        # the templates in static/email render a text version of their own
        text = html_to_text(html)

    recipient_list: list[str] = []
    for recipient in recipients:
        if isinstance(recipient, str):
            recipient_list.append(recipient)
        elif isinstance(recipient, EmailRecipient):
            recipient_list.append(f"{recipient.name} <{recipient.email}>")
        elif isinstance(recipient, UserEntity):
            full_name = recipient.attrib.full_name or recipient.name
            recipient_list.append(f"{full_name} <{recipient.attrib.email}>")

    # run send_smtp_email in a thread (we are in an async function)

    if mailing_enabled == "smtp":
        loop = asyncio.get_event_loop()
        try:
            with ThreadPoolExecutor() as executor:
                task = loop.run_in_executor(
                    executor,
                    send_smtp_email,
                    recipient_list,
                    subject,
                    text,
                    html,
                )
                await asyncio.gather(task)
        except AssertionError:
            if raise_on_error:
                raise
        except Exception:
            log_traceback("Error while sending email")
            if raise_on_error:
                raise
            return
        else:
            return

    elif mailing_enabled == "api":
        await send_api_email(recipient_list, subject, text, html)


async def get_studio_logo_url(base_url: str | None) -> str:
    file_name: str | None = None
    if base_url:
        config = await get_server_config()
        customization = config.customization
        file_name = customization.studio_logo
    if not file_name:
        return "https://static.ynput.io/AYON_whiteG_dot.png"
    return f"{base_url}/static/customization/{file_name}"


class EmailTemplate:
    """Render AYON emails from the templates in static/email.

    `plain=True` renders the plain text version of the same template: the
    building blocks of components.jinja2 have a text form for it (`__plain__`).
    """

    def __init__(self) -> None:
        # TODO: async rendering
        # Values are escaped: names, comments and other user input end up in emails.
        # Pass markupsafe.Markup for a value that is HTML already.
        loader = jinja2.FileSystemLoader("static/email")
        self.env = jinja2.Environment(loader=loader, autoescape=True)
        # plain text is not HTML, nothing to escape there
        self.plain_env = jinja2.Environment(loader=loader, autoescape=False)

    async def _context(
        self, context: dict[str, Any] | None, base_url: str | None, plain: bool
    ) -> dict[str, Any]:
        return {
            "base_url": base_url,
            "studio_logo_url": await get_studio_logo_url(base_url),
            **(context or {}),
            "__plain__": plain,
        }

    async def render(
        self,
        template: str,
        context: dict[str, Any] | None = None,
        base_url: str | None = None,
        *,
        plain: bool = False,
    ) -> str:
        env = self.plain_env if plain else self.env
        template_obj = env.from_string(template)
        result = template_obj.render(await self._context(context, base_url, plain))
        return tidy_text(result) if plain else result

    async def render_template(
        self,
        template_name: str,
        context: dict[str, Any] | None = None,
        base_url: str | None = None,
        *,
        plain: bool = False,
    ) -> str:
        env = self.plain_env if plain else self.env
        template = env.get_template(template_name)
        result = template.render(await self._context(context, base_url, plain))
        return tidy_text(result) if plain else result


def tidy_text(text: str) -> str:
    """Drop the indentation of the template and repeated empty lines."""
    lines = [line.strip() for line in text.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
