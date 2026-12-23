import json

import pytest

from fastapi import HTTPException

from roadmap.common import _build_host_inventory_query
from roadmap.common import _build_host_uuids_query
from roadmap.common import _tags_filter
from roadmap.common import get_scope_tags
from roadmap.tags import InvalidTagError
from roadmap.tags import MAX_COMPONENT_LENGTH
from roadmap.tags import nested_tags
from roadmap.tags import parse_tags
from roadmap.tags import Tag


# The tag foreman_rh_cloud actually sets. Its value is full of quotes and
# spaces, so it doubles as the "awkward characters survive" case.
SAT_IAM_TAG = 'sat_iam/scope=U:"admin"O:"Default Organization"L:"*"'


class TestParsing:
    def test_the_tag_the_satellite_plugin_sets(self):
        tag = Tag.from_string(SAT_IAM_TAG)

        assert tag.namespace == "sat_iam"
        assert tag.key == "scope"
        assert tag.value == 'U:"admin"O:"Default Organization"L:"*"'

    @pytest.mark.parametrize(
        ("string_tag", "expected"),
        (
            ("ns/key=value", {"ns": {"key": ["value"]}}),
            # No namespace. Inventory nests these under a literal "null",
            # because it uses a None dict key that serialises that way.
            ("key=value", {"null": {"key": ["value"]}}),
            # No value means "this namespace and key, with anything".
            ("ns/key", {"ns": {"key": []}}),
            # Percent-encoding is decoded before matching.
            ("ns/key=a%20b", {"ns": {"key": ["a b"]}}),
        ),
    )
    def test_nested_shape_matches_inventory(self, string_tag, expected):
        assert Tag.from_string(string_tag).nested() == expected

    def test_a_key_may_contain_a_slash(self):
        """Faithful to inventory's regex, which only takes the first segment
        as the namespace."""
        tag = Tag.from_string("a/b/c=d")

        assert tag.namespace == "a"
        assert tag.key == "b/c"

    @pytest.mark.parametrize("string_tag", ("", "=value"))
    def test_a_tag_without_a_key_is_rejected(self, string_tag):
        with pytest.raises(InvalidTagError):
            Tag.from_string(string_tag)

    def test_an_over_long_component_is_rejected(self):
        with pytest.raises(InvalidTagError, match="longer than"):
            Tag.from_string(f"ns/key={'x' * (MAX_COMPONENT_LENGTH + 1)}")

    def test_empty_strings_are_skipped_rather_than_rejected(self):
        """`?tags=` is not an attempt to filter, so it is not an error."""
        assert parse_tags(["", "   ", "ns/key=value"]) == [Tag(namespace="ns", key="key", value="value")]

    def test_nested_tags_serialises_one_document_per_tag(self):
        bound = nested_tags(parse_tags(["a/b=c", "d/e=f"]))

        assert [json.loads(doc) for doc in bound] == [{"a": {"b": ["c"]}}, {"d": {"e": ["f"]}}]


class TestDependency:
    async def test_no_tags_is_not_an_error(self):
        """Hosted deployments send no tags; RBAC has already scoped the read."""
        assert await get_scope_tags(None) == []
        assert await get_scope_tags([]) == []

    async def test_tags_are_returned_ready_to_bind(self):
        assert await get_scope_tags([SAT_IAM_TAG]) == nested_tags(parse_tags([SAT_IAM_TAG]))

    async def test_a_malformed_tag_is_a_400_not_a_dropped_filter(self):
        """The filter is an authorization boundary. Ignoring a tag that failed
        to parse would widen the result set to the whole organization, which
        is the one failure this must never do quietly."""
        with pytest.raises(HTTPException) as exc_info:
            await get_scope_tags([f"ns/key={'x' * 300}"])

        assert exc_info.value.status_code == 400


class TestQueryBuilding:
    def test_no_tags_adds_no_filter(self):
        assert _tags_filter([]) == ""

    def test_tags_are_bound_never_interpolated(self):
        """The tag value carries quotes and spaces. It must reach the database
        as a parameter, not as SQL."""
        query = _build_host_inventory_query(tags=nested_tags(parse_tags([SAT_IAM_TAG])))

        assert ":tags" in query
        assert "Default Organization" not in query

    def test_the_filter_matches_any_of_the_tags(self):
        query = _build_host_inventory_query(tags=['{"a":{"b":["c"]}}'])

        assert "unnest" in query
        assert "h.tags @> scope_tag.tag::jsonb" in query

    def test_tags_narrow_groups_rather_than_replacing_them(self):
        """A caller restricted by both has to satisfy both."""
        query = _build_host_inventory_query(host_groups={"group-1"}, tags=['{"a":{"b":["c"]}}'])

        assert ":host_groups" in query
        assert ":tags" in query

    def test_the_uuid_query_is_filtered_too(self):
        """Host ids are the input to the POST /hosts endpoints, so leaving
        this unscoped would leak the ids of hosts the caller cannot read."""
        query = _build_host_uuids_query(set(), ['{"a":{"b":["c"]}}'])

        assert ":tags" in query
