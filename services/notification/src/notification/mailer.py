# Copyright 2026 The Nexus Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""The Mailer interface and its SMTP implementation."""

import asyncio
import smtplib
from email.message import EmailMessage
from typing import Protocol

# The timeout of each socket operation, the connect included. It must stay well inside the 10 s that
# TLM's operator gives a whole hook call, so a mail server that is down, or whose packets a policy
# drops, gets a 502 smtp_unavailable back to the operator instead of a client timeout.
SMTP_TIMEOUT_SECONDS = 5

# What a failed send may raise. The app maps these to 502 smtp_unavailable.
SEND_ERRORS = (smtplib.SMTPException, OSError)


class Mailer(Protocol):
    async def send(self, message: EmailMessage) -> None:
        """Hand the message to the mail server. Raises one of SEND_ERRORS on failure."""
        ...


class SmtpMailer:
    """Plain SMTP with no auth and no TLS (decision 44 allows this for the demo Mailpit)."""

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port

    async def send(self, message: EmailMessage) -> None:
        await asyncio.to_thread(self._send, message)

    def _send(self, message: EmailMessage) -> None:
        with smtplib.SMTP(self.host, self.port, timeout=SMTP_TIMEOUT_SECONDS) as smtp:
            smtp.send_message(message)
