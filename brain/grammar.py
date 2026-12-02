"""GBNF grammar generation and JSON-schema validation.

Small local models drift: they wrap JSON in prose, add markdown, or invent keys.
Two defences are used together:

1. A GBNF grammar generated from a JSON schema is handed to llama.cpp so the
   sampler can only emit structurally valid output.
2. :func:`validate` re-checks the parsed object, clamping prose fallbacks and
   reporting precise errors instead of trusting the model.

Only the subset of JSON Schema Vespera actually uses is supported; anything else
raises a clear ``ValueError`` at startup rather than producing an invalid grammar.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

_SUPPORTED_TYPES = {"object", "string", "number", "integer", "boolean", "array"}

#: The speech envelope the persona model must emit. Kept in sync with the
#: output contract in :mod:`brain.prompt` and parsed by the orchestrator.
REPLY_EMOTIONS: tuple[str, ...] = (
    "neutral",
    "happy",
    "smug",
    "tsundere",
    "shy",
    "annoyed",
    "angry",
    "jealous",
    "sad",
    "worried",
    "playful",
    "affectionate",
    "surprised",
)

REPLY_ENVELOPE_SCHEMA: Mapping[str, Any] = {
    "type": "object",
    "required": ["reply", "emotion", "language"],
    "additionalProperties": False,
    "properties": {
        "reply": {"type": "string", "maxLength": 1200},
        "emotion": {"type": "string", "enum": list(REPLY_EMOTIONS)},
        "language": {"type": "string", "maxLength": 8},
        "intensity": {"type": "number", "minimum": 0, "maximum": 1, "default": 0.5},
        "memory": {
            "type": "array",
            "maxItems": 3,
            "items": {"type": "string", "maxLength": 200},
        },
        "want_screen": {"type": "boolean", "default": False},
    },
}

#: Rule *bodies* (the ``name ::= `` prefix is added when assembling).
_STRING_RULES: Mapping[str, str] = {
    "string": '"\\"" char* "\\""',
    "char": '[^"\\\\\\x00-\\x1F] | "\\\\" (["\\\\/bfnrt] | "u" hex hex hex hex)',
    "hex": "[0-9a-fA-F]",
}
_NUMBER_RULES: Mapping[str, str] = {
    "number": '"-"? ( "0" | [1-9] [0-9]* ) ( "." [0-9]+ )? ( [eE] [+-]? [0-9]+ )?',
    "integer": '"-"? ( "0" | [1-9] [0-9]* )',
    "ws": "[ \\t\\n\\r]*",
}


def _quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


class _GrammarBuilder:
    def __init__(self) -> None:
        self.rules: dict[str, str] = {}
        self._counter = 0

    def _name(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}_{self._counter}"

    def value_rule(self, schema: Mapping[str, Any]) -> str:
        """Return a rule reference for ``schema``, generating dependencies."""

        if not isinstance(schema, Mapping):
            raise ValueError(f"schema must be an object, got {type(schema).__name__}")

        if "enum" in schema:
            values = schema["enum"]
            if not isinstance(values, list) or not values:
                raise ValueError("enum must be a non-empty list")
            alternatives = []
            for value in values:
                if isinstance(value, str):
                    alternatives.append(_quote(value))
                elif isinstance(value, bool):
                    alternatives.append("true" if value else "false")
                elif isinstance(value, (int, float)):
                    alternatives.append(_quote(str(value)))
                else:
                    raise ValueError(f"unsupported enum value {value!r}")
            name = self._name("enum")
            self.rules[name] = " | ".join(alternatives)
            return name

        schema_type = schema.get("type")
        if isinstance(schema_type, list):
            refs = [self.value_rule({**schema, "type": item}) for item in schema_type]
            name = self._name("union")
            self.rules[name] = " | ".join(refs)
            return name
        if schema_type is None:
            # Permissive fallback for schemas that only constrain with `required`.
            schema_type = "object" if ("properties" in schema or "required" in schema) else "string"
        if schema_type not in _SUPPORTED_TYPES:
            raise ValueError(f"unsupported schema type {schema_type!r}")

        if schema_type == "boolean":
            return "boolean"
        if schema_type == "number":
            return "number"
        if schema_type == "integer":
            return "integer"
        if schema_type == "string":
            return "string"
        if schema_type == "array":
            items = schema.get("items", {"type": "string"})
            item_ref = self.value_rule(items)
            name = self._name("array")
            self.rules[name] = f'"[" ws ( {item_ref} ( ws "," ws {item_ref} )* )? "]" ws'
            return name
        if schema_type == "object":
            return self._object_rule(schema)
        raise AssertionError("unreachable")

    def _object_rule(self, schema: Mapping[str, Any]) -> str:
        properties = schema.get("properties", {})
        if not isinstance(properties, Mapping):
            raise ValueError("properties must be an object")
        required = set(schema.get("required", []))
        unknown_required = required - set(properties)
        if unknown_required:
            raise ValueError(f"required keys missing from properties: {sorted(unknown_required)}")
        return self._emit_object(properties, required)

    def _emit_object(self, properties: Mapping[str, Any], required: set[str]) -> str:
        name = self._name("object")
        ordered = list(properties.items())
        ordered.sort(key=lambda item: 0 if item[0] in required else 1)
        if not ordered:
            self.rules[name] = '"{" ws "}" ws'
            return name

        chunks: list[str] = []
        for index, (key, subschema) in enumerate(ordered):
            key_literal = _quote(f'"{key}"')
            value_ref = self.value_rule(subschema)
            pair = f"{key_literal} ws \":\" ws {value_ref}"
            if index == 0:
                chunks.append(f'"{{" ws {pair}')
            else:
                chunks.append(f'( ws "," ws {pair} )')
        body = " ".join(chunks)
        # Trailing optional properties are expressed as optional groups.
        tail_parts: list[str] = []
        for key, subschema in ordered:
            if key in required:
                continue
            value_ref = self.value_rule(subschema)
            key_literal = _quote(f'"{key}"')
            tail_parts.append(
                f'( ws "," ws {key_literal} ws ":" ws {value_ref} )?'
            )
        # Remove optional pairs already emitted above.
        required_count = sum(1 for key in properties if key in required)
        chunks = chunks[: max(1, required_count)]
        body = " ".join(chunks)
        rule = f'"{{" ws {body} ' + " ".join(tail_parts) + ' ws "}" ws'
        self.rules[name] = re.sub(r"\s+", " ", rule).strip()
        return name

    def build(self, schema: Mapping[str, Any]) -> str:
        root_ref = self.value_rule(schema)
        base: dict[str, str] = {
            **_STRING_RULES,
            **_NUMBER_RULES,
            "boolean": '"true" | "false"',
        }
        for name, rule in base.items():
            self.rules.setdefault(name, rule)
        # Root must be a named rule first for readability.
        lines = [f"root ::= {root_ref}"]
        for name, rule in self.rules.items():
            if name == "root":
                continue
            lines.append(f"{name} ::= {rule}")
        return "\n".join(lines)


def gbnf_for_schema(schema: Mapping[str, Any]) -> str:
    """Generate a llama.cpp GBNF grammar from a JSON-schema subset."""

    return _GrammarBuilder().build(schema)


def reply_grammar() -> str:
    """Grammar that constrains the persona model to the reply envelope."""

    return gbnf_for_schema(REPLY_ENVELOPE_SCHEMA)


def schema_defaults(schema: Mapping[str, Any]) -> dict[str, Any]:
    """Build a fully-populated default object from a schema (for fallbacks)."""

    if schema.get("type") == "object" or "properties" in schema:
        result: dict[str, Any] = {}
        for key, subschema in (schema.get("properties") or {}).items():
            if "default" in subschema:
                result[key] = subschema["default"]
            else:
                result[key] = _default_for(subschema)
        return result
    return {"value": _default_for(schema)}


def _default_for(schema: Mapping[str, Any]) -> Any:
    if "default" in schema:
        return schema["default"]
    if "enum" in schema and schema["enum"]:
        return schema["enum"][0]
    schema_type = schema.get("type")
    if schema_type == "string":
        return ""
    if schema_type in {"number", "integer"}:
        return float(schema.get("minimum", 0)) if schema_type == "number" else int(schema.get("minimum", 0))
    if schema_type == "boolean":
        return False
    if schema_type == "array":
        return []
    if schema_type == "object":
        return schema_defaults(schema)
    return None


_TYPE_PYTHON = {
    "object": dict,
    "array": list,
    "string": str,
    "boolean": bool,
    "number": (int, float),
    "integer": int,
}


def validate(value: Any, schema: Mapping[str, Any], *, path: str = "$") -> list[str]:
    """Validate ``value`` against the supported schema subset; returns errors."""

    errors: list[str] = []
    expected = schema.get("type")
    if expected is not None:
        if isinstance(expected, list):
            if not any(_matches_type(value, item) for item in expected):
                return [f"{path}: expected one of {expected}, got {type(value).__name__}"]
        elif not _matches_type(value, expected):
            return [f"{path}: expected {expected}, got {type(value).__name__}"]

    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: {value!r} is not one of {schema['enum']}")

    if isinstance(value, str) and "maxLength" in schema:
        limit = int(schema["maxLength"])
        if len(value) > limit:
            errors.append(f"{path}: string length {len(value)} exceeds {limit}")

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: {value} is below minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: {value} is above maximum {schema['maximum']}")

    if isinstance(value, Mapping):
        required = schema.get("required", [])
        for key in required:
            if key not in value:
                errors.append(f"{path}: missing required key {key!r}")
        properties = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            extra = set(value) - set(properties)
            for key in sorted(extra):
                errors.append(f"{path}: unexpected key {key!r}")
        for key, subschema in properties.items():
            if key in value:
                errors.extend(validate(value[key], subschema, path=f"{path}.{key}"))

    if isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            errors.extend(validate(item, schema["items"], path=f"{path}[{index}]"))
        if "maxItems" in schema and len(value) > int(schema["maxItems"]):
            errors.append(f"{path}: {len(value)} items exceed maxItems {schema['maxItems']}")
    return errors


def _matches_type(value: Any, expected: str) -> bool:
    python_type = _TYPE_PYTHON.get(expected)
    if python_type is None:
        return True
    if expected in {"number", "integer"} and isinstance(value, bool):
        return False
    if expected == "integer" and isinstance(value, float):
        return value.is_integer()
    return isinstance(value, python_type)


def normalize(value: Any, schema: Mapping[str, Any]) -> Any:
    """Coerce common model mistakes into schema-conforming values.

    Strings for arrays become one-element arrays, numeric strings become numbers
    and missing keys receive schema defaults. Returns a new object.
    """

    if not isinstance(schema, Mapping):
        return value
    expected = schema.get("type")

    if expected == "string" or ("enum" in schema and isinstance(value, str)):
        if isinstance(value, (list, tuple)):
            value = ", ".join(str(item) for item in value)
        return str(value) if value is not None else ""

    if expected in {"number", "integer"}:
        if isinstance(value, str):
            try:
                value = float(value.strip().rstrip("%"))
            except ValueError:
                return schema.get("default", 0)
        if isinstance(value, bool):
            return int(value)
        if expected == "integer" and isinstance(value, float):
            return int(value)
        if isinstance(value, (int, float)) and "minimum" in schema:
            value = max(schema["minimum"], value)
        if isinstance(value, (int, float)) and "maximum" in schema:
            value = min(schema["maximum"], value)
        return value

    if expected == "boolean":
        if isinstance(value, str):
            return value.strip().lower() in {"true", "yes", "1", "on"}
        return bool(value)

    if expected == "array":
        items = schema.get("items", {"type": "string"})
        if value is None:
            return []
        if not isinstance(value, list):
            value = [value]
        limit = int(schema.get("maxItems", len(value)))
        return [normalize(item, items) for item in value[:limit]]

    if expected == "object":
        properties = schema.get("properties", {})
        source = value if isinstance(value, Mapping) else {}
        result: dict[str, Any] = {}
        for key, subschema in properties.items():
            if key in source:
                result[key] = normalize(source[key], subschema)
            else:
                result[key] = _default_for(subschema)
        return result

    return value
