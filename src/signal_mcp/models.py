"""Data models for Signal messages, contacts, and groups."""

from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class Attachment:
    content_type: str
    filename: str
    local_path: str | None = None
    size: int | None = None
    width: int | None = None
    height: int | None = None
    caption: str | None = None
    id: str | None = None


@dataclass
class Message:
    id: str
    sender: str
    body: str
    timestamp: datetime
    attachments: list[Attachment] = field(default_factory=list)
    group_id: str | None = None
    recipient: str | None = None  # set for outgoing DMs
    quote_id: str | None = None
    reactions: dict[str, str] = field(default_factory=dict)  # emoji -> sender
    is_read: bool = False
    receipt_type: str | None = None  # "DELIVERY" or "READ" for receipt envelopes
    expires_in_seconds: int | None = None  # disappearing message timer
    view_once: bool = False            # view-once message
    is_reaction: bool = False          # this is a reaction message (not stored)
    # Optional incoming data (mentions, previews, polls, ...) keyed as in to_dict();
    # persisted as one JSON column so new signal-cli fields never need a migration.
    extras: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return self.extras | {
            "id": self.id,
            "sender": self.sender,
            "recipient": self.recipient,
            "body": self.body,
            "timestamp": self.timestamp.isoformat(),
            "attachments": [
                {
                    "content_type": a.content_type,
                    "filename": a.filename,
                    "local_path": a.local_path,
                    "size": a.size,
                    "width": a.width,
                    "height": a.height,
                    "caption": a.caption,
                    "id": a.id,
                }
                for a in self.attachments
            ],
            "group_id": self.group_id,
            "quote_id": self.quote_id,
            "reactions": self.reactions,
            "is_read": self.is_read,
            "receipt_type": self.receipt_type,
            "expires_in_seconds": self.expires_in_seconds,
            "view_once": self.view_once,
        }


@dataclass
class Contact:
    number: str
    uuid: str | None = None
    name: str | None = None
    given_name: str | None = None
    family_name: str | None = None
    profile_name: str | None = None
    about: str | None = None
    blocked: bool = False
    username: str | None = None
    nick_name: str | None = None
    nick_given_name: str | None = None
    nick_family_name: str | None = None
    note: str | None = None
    about_emoji: str | None = None
    has_avatar: bool = False
    is_archived: bool = False
    is_hidden: bool = False
    profile_sharing: bool = False
    unregistered: bool = False
    message_expiration_time: int = 0

    @property
    def display_name(self) -> str:
        # Prefer the user's nickname (Signal apps show it first), then explicit
        # contact name, then profile full name, then number
        if self.nick_name and self.nick_name.strip():
            return self.nick_name.strip()
        if self.name and self.name.strip():
            return self.name.strip()
        parts = " ".join(filter(None, [self.given_name, self.family_name])).strip()
        if parts:
            return parts
        return self.profile_name or self.number or ""

    def to_dict(self) -> dict:
        d = {
            "number": self.number,
            "uuid": self.uuid,
            "name": self.name,
            "given_name": self.given_name,
            "family_name": self.family_name,
            "profile_name": self.profile_name,
            "about": self.about,
            "blocked": self.blocked,
            "display_name": self.display_name,
        }
        optional = {
            "username": self.username,
            "nick_name": self.nick_name,
            "nick_given_name": self.nick_given_name,
            "nick_family_name": self.nick_family_name,
            "note": self.note,
            "about_emoji": self.about_emoji,
            "has_avatar": self.has_avatar,
            "is_archived": self.is_archived,
            "is_hidden": self.is_hidden,
            "profile_sharing": self.profile_sharing,
            "unregistered": self.unregistered,
            "message_expiration_time": self.message_expiration_time,
        }
        d.update({k: v for k, v in optional.items() if v})
        return d


@dataclass
class GroupMember:
    uuid: str
    number: str | None = None
    is_admin: bool = False
    label: str | None = None
    label_emoji: str | None = None

    def to_dict(self) -> dict:
        d: dict = {"uuid": self.uuid, "number": self.number, "is_admin": self.is_admin}
        if self.label:
            d["label"] = self.label
        if self.label_emoji:
            d["label_emoji"] = self.label_emoji
        return d


@dataclass
class Group:
    id: str
    name: str = ""
    members: list[GroupMember] = field(default_factory=list)
    description: str | None = None
    is_blocked: bool = False
    is_member: bool = True
    admins: list[str] = field(default_factory=list)  # uuids
    invite_link: str | None = None
    # pending = invited, not yet accepted; requesting = join requests awaiting admin approval
    pending_members: list[GroupMember] = field(default_factory=list)
    requesting_members: list[GroupMember] = field(default_factory=list)
    banned: list[GroupMember] = field(default_factory=list)
    permission_add_member: str | None = None
    permission_edit_details: str | None = None
    permission_send_message: str | None = None
    message_expiration_time: int = 0
    is_terminated: bool = False

    @property
    def member_count(self) -> int:
        return len(self.members)

    def to_dict(self) -> dict:
        d: dict = {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "member_count": self.member_count,
            "members": [m.to_dict() for m in self.members],
            "is_blocked": self.is_blocked,
            "is_member": self.is_member,
            "invite_link": self.invite_link,
        }
        for key, people in (
            ("pending_members", self.pending_members),
            ("requesting_members", self.requesting_members),
            ("banned", self.banned),
        ):
            if people:
                d[key] = [{"uuid": m.uuid, "number": m.number} for m in people]
        for key, value in (
            ("permission_add_member", self.permission_add_member),
            ("permission_edit_details", self.permission_edit_details),
            ("permission_send_message", self.permission_send_message),
            ("message_expiration_time", self.message_expiration_time),
            ("is_terminated", self.is_terminated),
        ):
            if value:
                d[key] = value
        return d


@dataclass
class SendResult:
    timestamp: int
    recipient: str
    success: bool
    error: str | None = None
    files: list = field(default_factory=list)  # {name, bytes} of each file that was sent
    confirmed: bool = True  # False: signal-cli gave no timestamp, so `timestamp` is the local clock
    warning: str | None = None  # the send worked, but something around it did not
