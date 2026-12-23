"""Host tag parsing for on-premise caller scoping.

Insights on Premises has no RBAC service. Authorization there is carried by a
host tag: foreman_rh_cloud computes the set of hosts a user may see, bulk-sets
a tag on exactly those hosts through the gateway's /tags endpoint, and appends
the same tag as a `tags` query parameter to every request it forwards. A
service that honours the parameter is scoped to the caller's hosts; one that
ignores it is not scoped at all.

The tag the plugin sets is

    sat_iam/scope=U:"<login>"O:"<organization>"L:"<location or *>"

but nothing here depends on that shape. Any namespace, key and value work, and
the parsing deliberately mirrors host-based inventory's own
(``app/utils.py``: ``Tag.from_string`` and ``Tag.create_nested_from_tags``) so
that a tag filtered here selects the same hosts it would there.
"""

import json
import re
import typing as t
import urllib.parse

from pydantic import BaseModel


# Same expression host-based inventory parses tags with. Namespace and value
# are optional; the key is not. The lookahead rejects a "/" appearing after
# the namespace has already been taken.
_TAG_RE = re.compile(r"^((?P<namespace>[^=/]+)/)?(?P<key>(?!.*/=)[^=]+)(=(?P<value>[^=/]+))?$")

# Host-based inventory rejects any decoded component longer than this.
MAX_COMPONENT_LENGTH = 255


class InvalidTagError(ValueError):
    """A tag string is not in namespace/key=value form."""


class Tag(BaseModel):
    namespace: str | None = None
    key: str
    value: str | None = None

    @classmethod
    def from_string(cls, string_tag: str) -> "Tag":
        """Parse "namespace/key=value", percent-decoding each part.

        Raise InvalidTagError rather than returning None, so a malformed tag
        becomes a 400 instead of silently widening the result set. That matters
        here more than it does in inventory: a dropped tag filter is a dropped
        authorization boundary.
        """
        match = _TAG_RE.match(string_tag)
        if match is None:
            raise InvalidTagError(f"Not a valid tag: {string_tag!r}")

        parts: dict[str, str | None] = {}
        for name, raw in match.groupdict().items():
            if raw is None:
                parts[name] = None
                continue

            decoded = urllib.parse.unquote(raw)
            if len(decoded) > MAX_COMPONENT_LENGTH:
                raise InvalidTagError(f"Tag {name} is longer than {MAX_COMPONENT_LENGTH} characters")

            parts[name] = decoded

        if not parts.get("key"):
            raise InvalidTagError(f"Tag has no key: {string_tag!r}")

        return cls(namespace=parts["namespace"], key=t.cast(str, parts["key"]), value=parts["value"])

    def nested(self) -> dict[str, dict[str, list[str]]]:
        """Return the tag in the nested shape stored in hbi.hosts.tags.

        A tag with no value becomes an empty value list, which containment
        treats as "this namespace and key exist, with any value".
        """
        namespace = self.namespace if self.namespace is not None else "null"
        return {namespace: {self.key: [self.value] if self.value is not None else []}}


def parse_tags(string_tags: t.Iterable[str]) -> list[Tag]:
    """Parse several tag strings, skipping empty ones.

    Empty strings come from a caller sending `?tags=`, which is not an attempt
    to filter and should not be an error. A non-empty malformed tag still
    raises.
    """
    return [Tag.from_string(string_tag) for string_tag in string_tags if string_tag.strip()]


def nested_tags(tags: t.Iterable[Tag]) -> list[str]:
    """Serialise tags for binding as a text[] of jsonb containment operands.

    One JSON document per tag, because the filter matches a host that carries
    any one of them, the same way inventory ORs its tag filters.
    """
    return [json.dumps(tag.nested(), separators=(",", ":"), sort_keys=True) for tag in tags]
