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
"""WorkspaceStore: channels and their members. One tenant is one workspace (owner default QA2).

The handlers depend on this interface only. MemoryStore serves tests and STORE_BACKEND=memory;
workspace.postgres.PostgresStore serves a tenant.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

GENERAL = "general"
GENERAL_TOPIC = "Everyone in the workspace"


class NameTaken(Exception):
    """A channel with this name exists."""


class ChannelNotFound(Exception):
    """No channel has this id."""


class StoreUnavailable(Exception):
    """The backend failed or timed out. The message holds an error class or SQLSTATE, no data."""


@dataclass(frozen=True)
class Channel:
    id: uuid.UUID
    name: str
    topic: str | None
    created_by: uuid.UUID | None
    created_at: datetime


@dataclass(frozen=True)
class Member:
    user_id: uuid.UUID
    channel_id: uuid.UUID | None  # None in the workspace-wide list
    joined_at: datetime


class WorkspaceStore(Protocol):
    async def create_channel(self, name: str, topic: str | None, created_by: uuid.UUID) -> Channel:
        """Creates the channel and joins its creator. Raises NameTaken."""
        ...

    async def list_channels(self) -> list[Channel]: ...

    async def join(self, channel_id: uuid.UUID, user_id: uuid.UUID) -> tuple[Member, bool]:
        """Adds the member; the bool is True when it is new. Raises ChannelNotFound."""
        ...

    async def members(self, channel_id: uuid.UUID | None) -> list[Member]:
        """A channel's members, or with None the distinct workspace members (earliest join)."""
        ...

    async def join_general(self, user_id: uuid.UUID) -> None:
        """Adds the user to #general if they aren't in it yet."""
        ...

    async def ping(self) -> None: ...

    async def close(self) -> None: ...


class MemoryStore:
    """One process only. The migration's #general seed is created here on construction."""

    def __init__(self) -> None:
        self._channels: dict[uuid.UUID, Channel] = {}
        self._members: dict[tuple[uuid.UUID, uuid.UUID], datetime] = {}
        general = Channel(uuid.uuid4(), GENERAL, GENERAL_TOPIC, None, datetime.now(UTC))
        self._channels[general.id] = general

    async def create_channel(self, name: str, topic: str | None, created_by: uuid.UUID) -> Channel:
        if any(c.name == name for c in self._channels.values()):
            raise NameTaken(name)
        channel = Channel(uuid.uuid4(), name, topic, created_by, datetime.now(UTC))
        self._channels[channel.id] = channel
        self._members[(channel.id, created_by)] = channel.created_at
        return channel

    async def list_channels(self) -> list[Channel]:
        return sorted(self._channels.values(), key=lambda c: c.name)

    async def join(self, channel_id: uuid.UUID, user_id: uuid.UUID) -> tuple[Member, bool]:
        if channel_id not in self._channels:
            raise ChannelNotFound(str(channel_id))
        key = (channel_id, user_id)
        created = key not in self._members
        if created:
            self._members[key] = datetime.now(UTC)
        return Member(user_id, channel_id, self._members[key]), created

    async def members(self, channel_id: uuid.UUID | None) -> list[Member]:
        if channel_id is None:
            first: dict[uuid.UUID, datetime] = {}
            for (_, user), joined in self._members.items():
                first[user] = min(joined, first.get(user, joined))
            return sorted((Member(u, None, j) for u, j in first.items()), key=_by_join)
        if channel_id not in self._channels:
            raise ChannelNotFound(str(channel_id))
        found = [Member(u, c, j) for (c, u), j in self._members.items() if c == channel_id]
        return sorted(found, key=_by_join)

    async def join_general(self, user_id: uuid.UUID) -> None:
        general = next(c for c in self._channels.values() if c.name == GENERAL)
        await self.join(general.id, user_id)

    async def ping(self) -> None:
        return None

    async def close(self) -> None:
        return None


def _by_join(member: Member) -> tuple[datetime, str]:
    return member.joined_at, str(member.user_id)
